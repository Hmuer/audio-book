"""W250：原创闸门（B）。

分两层，成本严格分离：

1. **库内零成本检查**（`find_library_matches`）：标题 ≥0.85 / logline·theme
   ≥0.65 / 六要素重合 ≥3，毫秒级，每层可跑。
2. **外部检索 + LLM 判定**（`check_item_originality`）：6 次检索、最多 10 个候选、
   ≤300 字摘录；只对「≥2 要素重合」或「标题 ≥0.85」的候选复核。

外部闸门只允许挂在两个点：`premise → inspiration_item`、`item → create_project`。
本仓库尚无 premise 层，因此先提供 `check_item_originality` / `gate_item`，
实际接线只有 item→project（见 W250 报告「遗留项」）。

判定原则：
- 规则表优先，LLM 只复核候选；LLM 给的每条要素必须带**逐字 quote**，
  quote 在摘录里找不到 -> 该要素不计；
- `high` 必须 ≥3 个有效要素 quote，否则最多 `review`；
- temperature=0 连判两次，不一致降 `review`；
- 检索失败 / 可用候选 <3 / 抽取失败 / 判定失败 -> `unknown`，**不放行**；
- `unchecked` 与 `unknown` 文案可辨，绝不显示成「通过」。

W447：抽取器/判定器的输出预算按 reasoning 模型给足，并统一走「截断 → 升档重试一次」
（`_chat_structured_escalating`）；升档后仍截断才按上面的原口径回退。
"""
from __future__ import annotations

import asyncio
import difflib
import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field
from sqlalchemy import select

from ...ai.base import LLMTruncatedError
from ...ai.factory import get_llm
from .collect import (
    EXCERPT_LIMIT,
    SourceFetchError,
    _call_web_search,
    _enrich_urls,
    _resolve_search_llm,
)
from .searxng import QUERY_CONCURRENCY as SEARX_QUERY_CONCURRENCY
from .searxng import SearchHit, provider_name, searx_search
from .fulltext import (
    FULLTEXT_CHARS,
    FULLTEXT_MIN_INTERVAL,
    FULLTEXT_TIMEOUT_SECONDS,
)

logger = logging.getLogger(__name__)

#: 判定器/抽取器版本（证据表 prompt_version）
PROMPT_VERSION = "orig-v1"
#: 证据复用窗口（小时）。W283：生成后自动检查已落库的结论，建项目时直接复用；
#: 窗口从 30 天收紧到 24 小时——要素或模板版本变了、或超过一天才重新检索判定。
REUSE_HOURS = 24
#: 库内三通道阈值
TITLE_RATIO = 0.85
TEXT_RATIO = 0.65
ELEMENT_OVERLAP = 3
#: 判定阈值
HIGH_ELEMENT_COUNT = 3
REVIEW_ELEMENT_COUNT = 2
#: 外部检索参数
QUERY_COUNT = 6
QUERY_TOP_N = 5
CANDIDATE_LIMIT = 10
MIN_USABLE_CANDIDATES = 3
#: W289：送判（把候选交给 LLM 判定）的标题相似度下限。
#: 检索标题被站点后缀稀释前，同名作品只有 0.48；改名照搬（短剧《工科状元：金殿复试》
#: →《工科生的金殿复试》）约 0.55——两者都低于原路由的 TITLE_RATIO(0.85)，于是
#: 「检索已经找到」却永不进判定。改后 0.5 覆盖这两类，只放宽「看哪些证据」，
#: 判定门槛（≥3 blocked / 2 review / 逐字 quote）一个字不动。
ROUTE_TITLE_RATIO = 0.5
#: W289：判定只对「有实质简介」的候选有意义——300 字简介是平台样板（`QQ阅读提供…
#: 在线阅读服务`）时判定无 quote 可引，只能给 low。因此对排名前 `ROUTE_RICH_TOP`
#: 的「有实质简介」候选也送判；样板候选不送（省调用，也不会因此放行）。
ROUTE_RICH_TOP = 3
#: 简介算「有实质内容」的下限：至少 100 字且不含平台样板话术。
RICH_EXCERPT_MIN = 100
_RICH_BOILERPLATE = ("在线阅读服务", "在线阅读小说", "本站提供", "欢迎关注", "最新章节")
#: W292：正文抓取路由——排名前 `FULLTEXT_ROUTE_TOP` 或标题（去后缀后）≥`ROUTE_TITLE_RATIO`
#: 的候选，抓约 2000 字正文给判定；抓不到退回 ≤300 字摘要（`evidence=snippet`）。
FULLTEXT_ROUTE_TOP = 2
#: W292：标题命中是强信号，额外把第 4–6 名也送判（这部分只用摘要，不抓正文）。
TITLE_EXTRA_TOP = 6
#: 判定证据类型（写进证据行，便于事后核账：这次到底看的是正文还是摘要）
EVIDENCE_FULLTEXT = "fulltext"
EVIDENCE_SNIPPET = "snippet"
#: 证据行里单条 quote 上限（W292：正文命中也要截断，原文不进库）
QUOTE_MAX_CHARS = 200
EXCERPT_CHARS = 300
QUERY_CONCURRENCY = 3
SEARCH_TIMEOUT_SECONDS = 90.0

#: W289：检索系统提示。网关实测——同一查询不加这句时模型常在 0 次 web_search_call
#: 的情况下直接作答（长查询 1/1、普通短查询 1/1、短查询批次 1/3 不触发），
#: 加上后 3/3 触发、每次 2–3 次搜索；配合 tool_choice="required" 作二次加固。
#: 指令只约束「必须先搜再答」，不改判定口径。
SEARCH_INSTRUCTIONS = (
    "你是中文网络检索器。收到检索词后必须先调用 web_search（一次可发起多个检索词），"
    "再依据检索结果作答；禁止在检索前给出任何结论。"
)


def _search_call_queries(payload: dict[str, Any], limit: int = 6) -> list[str]:
    """取出网关实际执行的检索词（output 里 web_search_call 的 action.query）。

    证据里同时记「我们发的查询」和「网关真搜的词」，才能核对改写有没有丢要素。
    """
    out: list[str] = []
    output = payload.get("output") if isinstance(payload, dict) else None
    for item in output if isinstance(output, list) else []:
        if not isinstance(item, dict) or item.get("type") != "web_search_call":
            continue
        action = item.get("action")
        if not isinstance(action, dict):
            continue
        raw = action.get("query") or action.get("queries")
        for q in (raw if isinstance(raw, list) else [raw]):
            if isinstance(q, str) and q.strip() and q.strip() not in out:
                out.append(q.strip()[:120])
        if len(out) >= limit:
            break
    return out[:limit]

ELEMENT_CODES = ("E1", "E3", "E4", "E5", "E6")
ELEMENT_LABELS = {
    "E1": "身份/主角设定",
    "E3": "核心冲突",
    "E4": "世界规则/金手指",
    "E5": "关键道具",
    "E6": "独特组合",
}

_WS_RE = re.compile(r"\s+")
_PUNCT_RE = re.compile(r"[\s\-—_|:：,，.。!！?？\"'“”‘’()（）\[\]【】<>《》·、；;…]+")

#: 标题核心共有 ≥N 个汉字：给「千秋契 / 千秋契·玉符万年」这类同核心标题留通道
TITLE_CORE_MIN = 3


class OriginalityGateError(RuntimeError):
    """原创闸门拒绝（API 层映射 409 + code）。"""

    code = "ORIGINALITY_REVIEW"
    status = 409

    #: 明确 code：high / review / unknown / 重复分别可辨，前端不靠文案猜
    CODE_BY_STATUS = {
        "blocked": "ITEM_ORIGINALITY_HIGH",
        "review": "ITEM_ORIGINALITY_REVIEW",
        "unknown": "ORIGINALITY_UNKNOWN",
    }

    def __init__(self, item_id: int, status: str, *, risk: str = "",
                 message: str = "", check_id: int | None = None,
                 code: str = "") -> None:
        self.item_id = int(item_id)
        self.originality_status = str(status)
        self.risk_level = str(risk or "")
        self.check_id = check_id
        self.code = (code or self.CODE_BY_STATUS.get(self.originality_status)
                     or "ORIGINALITY_REVIEW")
        default = {
            "blocked": "原创风险高：已发现同要素作品，禁止建项目/付费生成",
            "review": "原创风险待人工确认：确认前不得建项目/付费生成",
            "unknown": "原创检查未完成（检索或判定不可用），不得按通过放行",
        }.get(status, "原创检查未通过")
        super().__init__(message or default)


class ProjectOriginalityHigh(RuntimeError):
    """项目级原创高风险：付费/生成入口拒绝（与 W246 冻结守卫并存）。"""

    code = "PROJECT_ORIGINALITY_HIGH"
    status = 409

    def __init__(self, drama_id: str, *, action: str = "", check_id: int | None = None) -> None:
        self.drama_id = str(drama_id)
        self.action = str(action or "")
        self.check_id = check_id
        msg = "项目原创风险高，已停止付费生成"
        if self.action:
            msg += f"（{self.action}被拒）"
        super().__init__(msg)


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------

class OriginalityElements(BaseModel):
    """六要素（E1/E3/E4/E5/E6 + 标题核心）。纯文本，不进灵感提示词。"""

    title_core: str = ""
    protagonist_identity: str = ""
    core_conflict: str = ""
    world_rule: str = ""
    key_prop: str = ""
    unique_combination: str = ""
    #: 用于检索的补充词（人物名、专有名词、时代）
    proper_nouns: list[str] = Field(default_factory=list)
    era: str = ""


class QuoteItem(BaseModel):
    element: str = ""
    quote: str = ""


class HitVerdict(BaseModel):
    url: str = ""
    title: str = ""
    matched_elements: list[str] = Field(default_factory=list)
    evidence: list[QuoteItem] = Field(default_factory=list)
    risk: str = ""
    reason: str = ""


class JudgeResult(BaseModel):
    candidates: list[HitVerdict] = Field(default_factory=list)


@dataclass(slots=True)
class Candidate:
    url: str
    title: str = ""
    platform: str = ""
    excerpt: str = ""
    fetched_at: datetime | None = None
    query_layer: str = ""

    def to_public(self) -> dict[str, Any]:
        return {
            "url": self.url, "title": self.title, "platform": self.platform,
            "excerpt": self.excerpt[:EXCERPT_CHARS],
            "fetched_at": (self.fetched_at or datetime.now(UTC)).isoformat(),
            "query_layer": self.query_layer,
        }


@dataclass(slots=True)
class SearchResult:
    candidates: list[Candidate] = field(default_factory=list)
    queries: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    #: 重试后仍 0 次 web_search_call 的查询数（W289：不是「0 结果」，是「没搜」）
    no_tool_calls: int = 0

    @property
    def usable(self) -> list[Candidate]:
        return [c for c in self.candidates if c.title.strip() and c.excerpt.strip()]


# ---------------------------------------------------------------------------
# 纯文本/规则
# ---------------------------------------------------------------------------

def normalize_text(text: Any) -> str:
    # W398：占位符先归一为不可比 token（空串），避免不同新条目因 `{{P1}}` 文本
    # 相同而 elements_hash / 要素重合全部撞车；纯占位符字段归一化为空串，会被跳过。
    from ..naming.placeholders import normalize_for_comparison

    return _PUNCT_RE.sub("", normalize_for_comparison(str(text or ""))).lower()


def normalize_title(title: Any) -> str:
    return normalize_text(title)


def text_similarity(a: Any, b: Any) -> float:
    na, nb = normalize_text(a), normalize_text(b)
    if not na or not nb:
        return 0.0
    return difflib.SequenceMatcher(None, na, nb).ratio()


def title_similarity(a: Any, b: Any) -> float:
    return text_similarity(normalize_title(a), normalize_title(b))


#: 搜索结果标题普遍带站点后缀（`_第2章 …在线阅读-QQ阅读`、`| 起点中文网`、`最新章节`），
#: 整串算标题相似度会被后缀稀释：同名作品的得分只有 0.48，低于 TITLE_RATIO，
#: 于是「检索已经找到同名作品」却从不送进判定，等于假放行。
_TITLE_SITE_CUT_RE = re.compile(
    r"[_|｜]|最新章节|全文免费阅读|在线阅读|全部章节|全文无弹窗|无弹窗|章节列表|"
    r"全文阅读|免费阅读|TXT下载|手机版|起点中文网|QQ阅读|番茄小说|红果|爱奇艺"
)


def candidate_title(title: Any) -> str:
    """把搜索结果标题还原成作品名（去掉站点后缀/章节尾巴），只用于相似度判定。"""
    s = str(title or "")
    m = _TITLE_SITE_CUT_RE.search(s)
    if m:
        s = s[:m.start()]
    return s.strip(" -—·:|｜")


# ---------------------------------------------------------------------------
# W336：标题硬信号（同名作品本身就是撞车，不能只靠 LLM 比要素）
# ---------------------------------------------------------------------------
#: 撞名的两种形态：整名一致 / 一方包含另一方（短边另需 ≥ TITLE_COLLISION_MIN_CHARS）。
TITLE_KEY_EXACT = "exact"
TITLE_KEY_CONTAINS = "contains"
#: 包含关系里较短一方的最小字数：「剑骨」这种两字名太泛，不按同名算。
TITLE_COLLISION_MIN_CHARS = 4

#: 标题尾部噪声。有声书/短剧站点把「有声小说」「全集」「第X章」「在线阅读」整串拼进
#: 标题，不切掉就比不出同名（如懒人听书《剑骨焚天有声小说全集（共127集）》）。
_TITLE_TAIL_CUT_RE = re.compile(
    r"有声小说|有声书|广播剧|评书|演播|播讲|全集|共\d+[集章]|"
    r"第[0-9零一二三四五六七八九十百千两]+[章节回卷集]|"
    r"在线收听|在线播放|全文无弹窗|连载|更新至|完结|TXT下载|手机版"
)
#: 括号注记（（共127集）/（作者）/【全本】）：比对同名时连内容一起丢掉。
_BRACKET_NOTE_RE = re.compile(r"[（(【\[][^）)】\]]*[）)】\]]")

#: 题材/玩法泛词：整名只剩这些词、或包含关系里的短边只剩这些词时不算同名，
#: 否则「规则怪谈」「重生」这类题材前缀会把同题材的长标题全部误杀。
_GENERIC_TITLE_TOKENS = frozenset({
    "规则怪谈", "怪谈", "无限流", "重生", "穿书", "穿越", "系统", "签到", "开局",
    "末世", "末日", "废土", "修仙", "仙侠", "玄幻", "奇幻", "都市", "古言", "现言",
    "战神", "赘婿", "神医", "龙王", "霸总", "甜宠", "虐恋", "火葬场", "白月光",
    "爽文", "逆袭", "反派", "女配", "炮灰", "读心", "灵异", "悬疑", "盗墓",
    "宫斗", "宅斗", "种田", "美食", "娱乐圈", "副本", "诡异", "恐怖", "惊悚",
    "星际", "机甲", "江湖", "武侠", "兵王", "特种兵", "谍战", "年代", "校园",
    "学霸", "考编", "小说", "有声", "全集", "合集", "短剧", "漫剧", "故事",
})

#: 撞名结论。**故意取 review 而不是 blocked**：`gate_item` 里 blocked 永远 409、
#: `allow_review` 也越不过，被规则误杀后只能改库；review 才能走既有的
#: 「force + override_reason（≤200 字，落库留痕）」放行，人确认「同名不同故事」
#: 之后照样能建项目。命中即 review，`passed` 不可能再出现（W336 的核心口径）。
#:
#: 「同名不同故事」的兜底路径（照代码现状写，别照着想当然）：
#: 1) 建项目时 `force=true` + `override_reason`：`gate_item` 对 review 放行并返回
#:    证据，调用方把决定写进项目（`api/inspiration_routes.py` 的 create 入口）；
#: 2) 人工证据（`model=w250-manual`/`gate_scope=manual`，见 `scripts/mark_originality_risk.py`）
#:    可以把结论定成 review 或 blocked——但**人工写 blocked 会把自己锁死**，要放行只能
#:    写 review；人工 review 之后机器撞名仍是 review，两边同级，闸门按 review 放行。
#: 3) `drama_authorizations` 的 `qa_unblock` 是**下游漫剧质检**的放行通道，不作用在
#:    本闸门：项目还没建出来，那条路走不到。别把它当兜底。
TITLE_COLLISION_STATUS = "review"
TITLE_COLLISION_RISK = "medium"
#: 撞名是单一信号（要素重合数未必 ≥2），分数记 review 档的 2.0。
TITLE_COLLISION_SCORE = 2.0


def title_key(title: Any) -> str:
    """比对同名用的标题归一化：去书名号/站点尾巴/平台后缀/括号注记，再 normalize_text。

    与 `candidate_title` 的区别：这里只服务「同名判定」，所以额外切掉
    `有声小说|全集|第X章` 这类平台后缀，并去掉「(共127集)」「(作者)」注记。
    """
    s = str(title or "").strip()
    for ch in "《》〈〉「」『』":
        s = s.replace(ch, "")
    m = _TITLE_SITE_CUT_RE.search(s)
    if m:
        s = s[:m.start()]
    m = _TITLE_TAIL_CUT_RE.search(s)
    if m:
        s = s[:m.start()]
    s = _BRACKET_NOTE_RE.sub("", s)
    return normalize_text(s)


def _generic_only(key: str) -> bool:
    """剥掉首尾的题材泛词后剩不下实义字 → 只是题材词，不算同名。

    先按整名查表再剥词：「规则怪谈」本身就在泛词表里，若先剥尾词「怪谈」只
    会剩「规则」两字，反被判成实义——这正是 W336 首版把题材前缀当同名的那类
    误杀，所以整名命中要第一时间短路。
    """
    rest = str(key or "")
    for _ in range(8):
        if not rest:
            return True
        if rest in _GENERIC_TITLE_TOKENS:
            return True
        peeled = False
        for tok in _GENERIC_TITLE_TOKENS:
            if rest.startswith(tok) and rest != tok:
                rest = rest[len(tok):]
                peeled = True
                break
            if rest.endswith(tok) and rest != tok:
                rest = rest[: -len(tok)]
                peeled = True
                break
        if not peeled:
            break
    return len(rest) <= 1 or rest in _GENERIC_TITLE_TOKENS


def title_collision_kind(a: Any, b: Any) -> str:
    """两条标题是否同一个作品名：`exact` / `contains` / ""（不算撞名）。"""
    ka, kb = title_key(a), title_key(b)
    if not ka or not kb:
        return ""
    if ka == kb:
        # 整名一致不设长度下限（排除空标题/单字），哪怕它本身是个题材词：
        # 「就叫这个名字」是最强的撞名信号，泛词误杀的风险只在包含关系里。
        return TITLE_KEY_EXACT if len(ka) >= 2 else ""
    short, long = (ka, kb) if len(ka) <= len(kb) else (kb, ka)
    if len(short) < TITLE_COLLISION_MIN_CHARS or short not in long:
        return ""
    if _generic_only(short):
        return ""
    return TITLE_KEY_CONTAINS


def own_titles(item: Any, elements: OriginalityElements) -> list[str]:
    """本条自己的作品名：灵感标题 + 要素里的 `title_core`，两路都要比。

    标题带副标题而 title_core 是浓缩名时（item18「规则怪谈：我在副本里当管理员」
    vs title_core「规则怪谈副本管理员」），撞名可能只对上其中一路。
    """
    out: list[str] = []
    for raw in (str(_item_get(item, "title", "") or ""),
                str(getattr(elements, "title_core", "") or "")):
        raw = raw.strip()
        if raw and raw not in out:
            out.append(raw)
    return out


def title_collisions(own: list[str], hits: list[Any]) -> list[dict[str, Any]]:
    """候选里与本条同名的那些。

    `hits` 既可以是 `Candidate`，也可以是 `to_public()` 的 dict——复用路径只能拿到
    库里存下的 dict，所以两种都要吃。库内命中（source=library）不参与：那条通道
    已经是要素重合 ≥3 的 hard block，不看标题。
    """
    rows: list[dict[str, Any]] = []
    for hit in hits:
        if isinstance(hit, dict):
            if str(hit.get("source") or "") == "library":
                continue
            url = str(hit.get("url") or "")
            title = str(hit.get("title") or "")
            platform = str(hit.get("platform") or "")
        else:
            url = str(getattr(hit, "url", "") or "")
            title = str(getattr(hit, "title", "") or "")
            platform = str(getattr(hit, "platform", "") or "")
        if not url or not title:
            continue
        kind, matched = "", ""
        for mine in own:
            found = title_collision_kind(mine, title)
            if found == TITLE_KEY_EXACT:
                kind, matched = found, mine
                break
            if found and not kind:
                kind, matched = found, mine
        if not kind:
            continue
        rows.append({
            "url": url, "title": title,
            "platform": platform or platform_of(url),
            "matched_title": matched, "kind": kind,
        })
    return rows


def title_collision_note(rows: list[dict[str, Any]]) -> str:
    """`error` 里的撞名摘要：`title_collision:<平台>`（多平台用 / 连接）。

    只给日志/排障用，前端不许从这里抠信息——结构化字段见
    `title_collision_rows()` / `title_collision_summary()`。
    """
    platforms: list[str] = []
    for row in rows:
        p = str(row.get("platform") or "") or "unknown"
        if p not in platforms:
            platforms.append(p)
    return "title_collision:" + "/".join(platforms)


def title_collision_summary(rows: list[dict[str, Any]]) -> str:
    """给人看的撞名一句话：`同名作品：<作品名>（<平台>）`（多条用；连接，截断 300 字）。

    作品名取「对本条哪一路标题撞上」（`matched_title`），比候选的 SEO 长标题好读
    得多；候选原始标题仍完整保留在证据行 `title` 里，前端要展示长串自己取。
    """
    parts = [
        f"同名作品：{r.get('matched_title') or r.get('title') or ''}"
        f"（{r.get('platform') or '未知平台'}）"
        for r in rows[:3] if str(r.get("matched_title") or r.get("title") or "")
    ]
    if not parts:
        return ""
    text = "；".join(parts)
    if len(rows) > 3:
        text += f"；等 {len(rows)} 条"
    return text[:300]


def mark_title_collisions(
    hits: list[dict[str, Any]], rows: list[dict[str, Any]],
) -> None:
    """把撞名标记写到证据行上（只加 JSON 键，不改表结构）。

    结构化：`title_collision: true` + `collision_kind`（exact/contains）+
    `collision_title`（对本条哪一路标题撞上的）；候选原始 `title`/`platform`/`url`
    原样保留，前端按结构渲染，不解析 `error`。
    """
    for row in rows:
        for hit in hits:
            if isinstance(hit, dict) and str(hit.get("url") or "") == row["url"]:
                hit["title_collision"] = True
                hit["collision_kind"] = row["kind"]
                hit["collision_title"] = row["matched_title"]
                break


def title_collision_rows(check: Any) -> list[dict[str, Any]]:
    """从证据里取结构化撞名行（前端/路由用，不解析 error 字符串）。

    两种证据都认：新证据带 `title_collision: true`；W336 之前的老证据靠
    `collision_kind` 也行（脚本重判时会补 true）。
    """
    try:
        hits = json.loads(str(getattr(check, "hits_json", "") or "[]"))
    except (TypeError, ValueError):
        return []
    rows: list[dict[str, Any]] = []
    if not isinstance(hits, list):
        return rows
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        kind = str(hit.get("collision_kind") or "")
        if not (hit.get("title_collision") or kind):
            continue
        url = str(hit.get("url") or "")
        rows.append({
            "url": url,
            "title": str(hit.get("title") or ""),
            "platform": str(hit.get("platform") or "") or platform_of(url),
            "kind": kind or TITLE_KEY_EXACT,
            "matched_title": str(hit.get("collision_title") or ""),
        })
    return rows


def _bigrams(text: str) -> set[str]:
    text = normalize_text(text)
    return {text[i:i + 2] for i in range(len(text) - 1)} if len(text) >= 2 else set()


def element_similarity(a: Any, b: Any) -> float:
    """单要素相似度：序列比 + 2-gram Jaccard 取较大值。"""
    na, nb = normalize_text(a), normalize_text(b)
    if not na or not nb:
        return 0.0
    seq = difflib.SequenceMatcher(None, na, nb).ratio()
    ga, gb = _bigrams(na), _bigrams(nb)
    jac = len(ga & gb) / len(ga | gb) if ga and gb else 0.0
    return max(seq, jac)


def _element_pairs(elements: OriginalityElements) -> dict[str, str]:
    return {
        "E1": elements.protagonist_identity,
        "E3": elements.core_conflict,
        "E4": elements.world_rule,
        "E5": elements.key_prop,
        "E6": elements.unique_combination,
    }


def element_overlap(a: OriginalityElements, b: OriginalityElements) -> list[str]:
    """返回重合要素 code 列表（单要素 ≥0.55 或 2-gram Jaccard ≥0.50）。"""
    pa, pb = _element_pairs(a), _element_pairs(b)
    hits: list[str] = []
    for code in ELEMENT_CODES:
        va, vb = pa.get(code, ""), pb.get(code, "")
        if not va or not vb:
            continue
        na, nb = normalize_text(va), normalize_text(vb)
        seq = difflib.SequenceMatcher(None, na, nb).ratio()
        ga, gb = _bigrams(na), _bigrams(nb)
        jac = len(ga & gb) / len(ga | gb) if ga and gb else 0.0
        if seq >= 0.55 or jac >= 0.50:
            hits.append(code)
    return hits


def elements_hash(elements: OriginalityElements) -> str:
    payload = json.dumps(elements.model_dump(), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _json_load(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            val = json.loads(raw)
            return val if isinstance(val, dict) else {}
        except (TypeError, ValueError):
            return {}
    return {}


def _item_get(item: Any, key: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(key, default)
    return getattr(item, key, default)


def local_elements(item: Any) -> OriginalityElements:
    """确定性抽取（零 LLM）：protagonist_json 四要素 + 题材 + 标题核心。

    W398：要素先做占位符归一（占位符→不可比空串），否则两条新灵感的
    identity/obstacle/golden_finger 都是 `{{P1}}`，elements_hash 与要素重合会全部撞车。
    """
    from ..naming.placeholders import normalize_for_comparison

    p = _json_load(_item_get(item, "protagonist_json", "{}"))
    title = normalize_for_comparison(str(_item_get(item, "title", "") or ""))
    genre_minor = str(_item_get(item, "genre_minor", "") or "")
    identity = normalize_for_comparison(str(p.get("identity") or ""))
    desire = normalize_for_comparison(str(p.get("desire") or ""))
    obstacle = normalize_for_comparison(str(p.get("obstacle") or ""))
    finger = normalize_for_comparison(str(p.get("golden_finger") or ""))
    # E3/E4 只认主角设定里的实字段，不拿 logline/theme 兜底：否则任何同题材同文案
    # 的两条都会凑出 3 个「要素」，库内直接判重误杀。
    core_conflict = obstacle
    unique = "；".join(x for x in (identity, finger, genre_minor) if x)
    if not identity and not finger:
        # W398：identity/finger 归一后为空（纯占位符）→ 只剩题材不算「独特组合」，
        # 否则同题材的新条目会在 E6 上互相重合。
        unique = ""
    proper: list[str] = []
    for i in (identity, desire, obstacle, finger):
        # 取「」/《》里的专有名词 + 3 字以上人名片段（保守，仅作检索补充）
        for m in re.findall(r"[「《]([^」》]{2,12})[」》]", i):
            if m not in proper:
                proper.append(m)
    return OriginalityElements(
        title_core=title, protagonist_identity=identity,
        core_conflict=core_conflict,
        world_rule=finger,
        key_prop=finger or (str(p.get("key_prop") or "")),
        unique_combination=unique,
        proper_nouns=proper[:6],
        era=str(p.get("era") or ""),
    )


# ---------------------------------------------------------------------------
# 库内查重
# ---------------------------------------------------------------------------

def find_library_matches(
    item: Any, others: Iterable[Any], *,
    title_ratio: float = TITLE_RATIO,
    text_ratio: float = TEXT_RATIO,
    min_elements: int = ELEMENT_OVERLAP,
    own_elements: OriginalityElements | None = None,
) -> list[dict[str, Any]]:
    """库内三通道重复候选（不含自身；按相似度倒序）。

    通道：标题 ≥0.85；max(logline, theme) ≥0.65；六要素重合 ≥3。
    """
    own = own_elements or local_elements(item)
    own_title = normalize_title(_item_get(item, "title", ""))
    own_logline = normalize_text(_item_get(item, "logline", ""))
    own_theme = normalize_text(_item_get(item, "theme", ""))
    out: list[dict[str, Any]] = []
    for prev in others or []:
        if prev is item:
            continue
        if _item_get(prev, "id") == _item_get(item, "id"):
            continue
        p_title = normalize_title(_item_get(prev, "title", ""))
        p_log = normalize_text(_item_get(prev, "logline", ""))
        p_theme = normalize_text(_item_get(prev, "theme", ""))
        channels: list[str] = []
        score = 0.0
        ts = difflib.SequenceMatcher(None, own_title, p_title).ratio() if own_title and p_title else 0.0
        if ts >= title_ratio:
            channels.append("title")
            score = max(score, ts)
        texts = 0.0
        for a, b in ((own_logline, p_log), (own_theme, p_theme)):
            if a and b:
                texts = max(texts, difflib.SequenceMatcher(None, a, b).ratio())
        if texts >= text_ratio:
            channels.append("text")
            score = max(score, texts)
        prev_elements = local_elements(prev)
        hits = element_overlap(own, prev_elements)
        if len(hits) >= min_elements:
            channels.append("elements")
            score = max(score, len(hits) / max(len(ELEMENT_CODES), 1))
        # 5/16 这类「同标题核心 + 要素重合」：标题 0.60 但核心词 3 字以上
        if "elements" in channels and "title" not in channels:
            core = _common_title_core(own_title, p_title)
            if core >= TITLE_CORE_MIN:
                channels.append("title_core")
        if channels:
            out.append({
                "item": prev,
                "item_id": _item_get(prev, "id"),
                "title": _item_get(prev, "title", ""),
                "channels": channels,
                "score": round(score, 4),
                "matched_elements": hits,
            })
    out.sort(key=lambda x: (x["score"], len(x["matched_elements"] or [])), reverse=True)
    return out


def _is_cjk(ch: str) -> bool:
    return "\u4e00" <= ch <= "\u9fff"


def _common_title_core(a: str, b: str) -> int:
    """最长公共连续汉字片段长度（标题核心）。"""
    best = 0
    for i in range(len(a)):
        for j in range(i + 1, len(a) + 1):
            sub = a[i:j]
            if len(sub) <= best or not all(_is_cjk(c) for c in sub):
                continue
            if sub in b:
                best = len(sub)
    return best


def item_duplicate_review_only(item: Any, match: dict[str, Any]) -> bool:
    """同源直改：item 标题 ≈ 其来源标题 ≥0.85，且与命中条目共享来源。

    生产里 14「没钱修什么仙」与其来源书名完全相同、且和 2 同源；
    D3 要求先标 review、不写 duplicate_of_id。这里用「来源标题」判定，
    不硬编条目/项目 id。
    """
    sources = _item_get(item, "sources", None) or []
    prev_sources = _item_get(match.get("item"), "sources", None) or []
    for s in sources:
        title = str(_item_get(s, "title", "") or "")
        if not title:
            continue
        if title_similarity(_item_get(item, "title", ""), title) < TITLE_RATIO:
            continue
        for ps in prev_sources:
            if (str(_item_get(ps, "url", "") or "") == str(_item_get(s, "url", "") or "")
                    or (_item_get(ps, "source_id") == _item_get(s, "source_id")
                        and str(_item_get(ps, "title", "") or "") == title)):
                return True
    return False


# ---------------------------------------------------------------------------
# 查询矩阵（6 条，三层各 2 条）
# ---------------------------------------------------------------------------

# W289：查询必须是「短关键词」，不是要素长句。旧版把 40–60 字要素句直接拼进
# 查询，网关侧模型读完长句就直接作答、不发起 web_search（实测 5/6 条查询 0 次
# 工具调用），于是「检索成功、结果为 0」其实是「根本没搜」。这里改成确定性切词：
# 按标点/连接词把要素切成 ≤14 字词块，每组查询的关键词部分 ≤20 字。
_QUERY_TERM_LIMIT = 14
_QUERY_KEYWORD_CAP = 20
_CUT_RE = re.compile(
    r"(?:以及|同时|并且|因为|所以|因此|使得|视为|成为|不再|不被|还要|反复|不断"
    r"|终于|甚至|一边|与|和|及|而|却|但|因|让|被|把|对|向|中|下|后|前|里|的|地|得"
    r"|[，。；、：！？（）()\[\]【】《》“”\"'·—])"
)
_CUT_TRIM = "，。；、：！？（）()[]【】《》“”\"'·— 的了"
_HEAD_CHARS = frozenset("的了是在就都也又还很最更而却但其该将这给从")


def _query_terms(text: str, *, limit: int = _QUERY_TERM_LIMIT,
                 max_terms: int = 3) -> list[str]:
    """把一段要素切成 ≤limit 字的词块（确定性，不调模型）。

    只在「标点 / 连接词」处切，切出来的都是原文连续子串，绝不拼出「有人的纽带」
    这类跨词碎片。去掉纯数字/单字残渣；查询词只求短与密，不追求完整句子。
    """
    rem = str(text or "").strip()
    out: list[str] = []
    while rem and len(out) < max_terms:
        while len(rem) > 8 and rem[0] in _HEAD_CHARS:
            rem = rem[1:]
        rem = rem.lstrip(_CUT_TRIM)
        if not rem:
            break
        cut = min(len(rem), limit)
        for m in _CUT_RE.finditer(rem):
            if 3 <= m.start() <= limit:
                cut = m.start()
                break
        term = rem[:cut].strip()
        rem = rem[cut:]
        if len(term) >= 2 and not re.fullmatch(r"[\d.\s]+", term):
            out.append(term.replace("，", " "))
    return out


def _key_terms(fields: list[tuple[str, int]], cap: int = _QUERY_KEYWORD_CAP) -> str:
    """按字段顺序取词块，整段关键词不超过 cap 字（放不下就停，宁可少不超长）。"""
    parts: list[str] = []
    total = 0
    for text, n in fields:
        for term in _query_terms(text, max_terms=n):
            extra = len(term) + (1 if parts else 0)
            if total + extra > cap:
                return " ".join(parts)
            parts.append(term)
            total += extra
    return " ".join(parts)


#: `{{KINDn}}` 及其它任何双花括号体（含半角/大小写/编号不合法的语法错误形态）。
#: 与 `naming.placeholders.ANY_BRACE_RE` 同形，这里不 import 那个模块是为了让
#: 查询构造保持零依赖（纯函数、可单测）。
_QUERY_PLACEHOLDER_RE = re.compile(r"\{\{[^{}\n]{0,40}\}\}")


def _strip_placeholders(text: Any) -> str:
    """W430：检索词词源里剔除未解析占位符（整个 `{{...}}` 连内部文本一起删）。

    为什么必须删「整段」而不是只删花括号：`{{ORG2}}` 去掉括号后还剩 `ORG2`，
    仍会被 `_query_terms` 当成一个 8 字的「关键词」送进搜索（生产 id=39 的第一条
    查询就是 `{{ORG2}} 无品抄档小吏 小说`）。占位符是待起名的空位，没有任何
    检索价值；纯占位符的要素删完即为空串，调用方（`_key_terms` / `_q`）会自然跳过。
    """
    raw = str(text or "")
    if not raw:
        return ""
    if "{{" not in raw and "}}" not in raw:  # 绝大多数要素不含占位符，快路径
        return raw
    # 整段删成空串（不是替换成空格）：占位符在中文里通常紧贴文字，改空格会在
    # 「小吏 的旧档」这类位置凭空插入分隔。
    cleaned = _QUERY_PLACEHOLDER_RE.sub("", raw)
    # 半截花括号（`{{P1}`、`P1}}`）上一步匹配不到，兜底只删括号字符，别把括号
    # 送进搜索（残留的 `P1` 属于语法错误数据，L0 校验本就会拦，这里不做二次解析）。
    cleaned = cleaned.replace("{", "").replace("}", "")
    return _WS_RE.sub(" ", cleaned).strip()


def build_queries(elements: OriginalityElements, item: Any) -> list[dict[str, str]]:
    """6 条固定层关键词查询（三层各 2 条）。

    W289 重写：旧版是 `f"{genre} 小说 {ident[:24]} {conflict[:24]}"` 这类 40–60 字
    长句，实测模型不触发 web_search。新版用 `_key_terms` 切成 2–4 个真实词块，
    另加一条「原标题 + 小说」：同名照搬是最典型的洗稿形态，标题检索精度最高。

    W430：新灵感文本里实名一律是 `{{KINDn}}` 占位符，起名阶段才会渲染；构造
    检索词前先把占位符整段剔除（只影响检索词，原创判定口径/入库/提示词不变）。
    """
    title = _strip_placeholders(_item_get(item, "title", "")).strip()
    ident = _strip_placeholders(elements.protagonist_identity).strip()
    conflict = _strip_placeholders(elements.core_conflict).strip()
    rule = _strip_placeholders(elements.world_rule).strip()
    # 去占位符后再做 `or rule` / `or prop` 的兜底，否则只剩 `{{ITEM1}}` 的字段
    # 会被当成「有值」，把唯一/道具层占满占位符残渣。
    prop = _strip_placeholders(elements.key_prop).strip() or rule
    unique = _strip_placeholders(elements.unique_combination).strip() or prop
    core = _strip_placeholders(elements.title_core).strip()
    genre = _strip_placeholders(_item_get(item, "genre_major", "")).strip()
    era = _strip_placeholders(elements.era).strip()
    proper = _strip_placeholders(", ".join(elements.proper_nouns or [])).strip()

    def _q(fields: list[tuple[str, int]], suffix: str, head: str = "") -> str:
        kw = _key_terms(fields)
        body = f"{head} {kw}".strip()
        if not body:
            return ""
        return f"{body} {suffix}"

    qs: list[str] = [
        f"{title} 小说" if title else "",
        _q([(conflict, 2)], "小说", genre),
        _q([(ident, 2), (rule, 1)], "小说"),
        _q([(unique, 2)], "设定"),
        _q([(conflict, 2)], "短剧"),
        _q([(core, 2)], "作品"),
    ]
    layers = ["L1", "L1", "L2", "L2", "L3", "L3"]
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for layer, q in zip(layers, qs):
        q = _WS_RE.sub(" ", q).strip()
        if not q or q in seen:
            continue
        seen.add(q)
        out.append({"layer": layer, "query": q})
    # 不足 6 条时用剩余要素补，仍保证短且不重复
    filler = [proper, era, prop, unique, core, conflict]
    for text in filler:
        if len(out) >= QUERY_COUNT:
            break
        kw = _key_terms([(text, 2)])
        if not kw:
            continue
        q = _WS_RE.sub(" ", f"{kw} 作品").strip()
        if q in seen:
            continue
        seen.add(q)
        out.append({"layer": layers[len(out) % 3], "query": q})
    return out[:QUERY_COUNT]


# ---------------------------------------------------------------------------
# 外部检索
# ---------------------------------------------------------------------------

_PLATFORM_MAP = {
    "qidian": "起点中文网", "fanqie": "番茄小说", "qinxiaoshuo": "七猫",
    "jinjiang": "晋江文学城", "zhihu": "知乎", "douban": "豆瓣",
    "bilibili": "B站", "weibo": "微博", "baidu": "百度",
    "toutiao": "今日头条", "changdunovel": "番茄小说",
}


def _url_key(url: str) -> str:
    """URL 去重键：忽略 query/fragment 与末尾斜杠（同一页不同参数只算一个候选）。"""
    raw = str(url or "").strip()
    if raw.startswith("//"):
        raw = "https:" + raw
    elif "://" not in raw:
        raw = "https://" + raw
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw.lower()
    host = (parts.hostname or "").lower()
    path = (parts.path or "/").rstrip("/") or "/"
    return f"{parts.scheme.lower()}://{host}{path}"


def dedupe_candidates(cands: list[Candidate]) -> list[Candidate]:
    """按 `_url_key` 去重（保留第一条），避免同一页把可用候选数冲高。"""
    seen: set[str] = set()
    out: list[Candidate] = []
    for cand in cands:
        key = _url_key(cand.url)
        if key in seen:
            continue
        seen.add(key)
        out.append(cand)
    return out


def platform_of(url: str) -> str:
    host = (url or "").split("//", 1)[-1].split("/", 1)[0].lower()
    for key, label in _PLATFORM_MAP.items():
        if key in host:
            return label
    return host or "未知平台"


async def _search_candidates_searxng(
    queries: list[dict[str, str]], *,
    timeout: float = SEARCH_TIMEOUT_SECONDS,
    client: httpx.AsyncClient | None = None,
) -> SearchResult:
    """SearXNG 通道：候选直接用返回的 title/content，不补抓整页。

    每条查询记一行与 magpie **同键结构**的 diagnostics（`web_search_calls` /
    `tokens` / `search_terms` 置 0 / 空），既有读这些字段的报告与前端不用改。
    仅当 `content` 为空时才逐 URL 补抓兜底（逐字引用必须有摘要）；标题与摘要都空
    的候选丢弃（与旧通道一致）。失败只累加 `errors`，`no_tool_calls` 恒为 0——
    `no_tool_call` / `provider_quota` 是 magpie 专属语义，这条通道不会出现。
    """
    result = SearchResult()
    own_client = client is None
    if client is None:
        client = httpx.AsyncClient(timeout=timeout, follow_redirects=True)
    sem = asyncio.Semaphore(SEARX_QUERY_CONCURRENCY)

    async def _one(q: dict[str, str]) -> list[tuple[SearchHit, str]]:
        async with sem:
            t0 = time.monotonic()
            layer = str(q.get("layer") or "")
            try:
                hits = await searx_search(
                    client, str(q.get("query") or ""), limit=QUERY_TOP_N,
                )
                result.queries.append({
                    "layer": q.get("layer"), "query": q.get("query"), "ok": True,
                    "result_count": len(hits), "raw_result_count": len(hits),
                    "web_search_calls": 0, "search_terms": [], "retried": False,
                    "tokens": 0,
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                })
                return [(hit, layer) for hit in hits]
            except Exception as e:  # noqa: BLE001 —— 单查询失败不能中断其它查询
                msg = f"{q.get('layer')}:{type(e).__name__}:{str(e)[:80]}"
                result.errors.append(msg)
                result.queries.append({
                    "layer": q.get("layer"), "query": q.get("query"), "ok": False,
                    "result_count": 0,
                    "web_search_calls": 0, "retried": False,
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                    "error": msg,
                })
                return []

    try:
        gathered = await asyncio.gather(*(_one(q) for q in queries))
        # 轮转合并，保证每个查询都有代表进入前 CANDIDATE_LIMIT
        merged: list[tuple[SearchHit, str]] = []
        seen: set[str] = set()
        for slot in range(QUERY_TOP_N):
            for rows in gathered:
                if slot >= len(rows):
                    continue
                hit, layer = rows[slot]
                key = _url_key(hit.url)
                if key in seen:
                    continue
                seen.add(key)
                merged.append((hit, layer))
        merged = merged[:CANDIDATE_LIMIT]
        if not merged:
            return result
        # 摘要空缺才补抓（返回的 content 通常够用；失败就保持空摘要，不阻塞）
        need = [hit.url for hit, _ in merged if not hit.snippet]
        enriched: dict[str, tuple[str, str]] = {}
        if need:
            logger.info("[inspiration] searxng 候选缺摘要，补抓 n=%d", len(need))
            for url, title, desc in await _enrich_urls(client, need):
                enriched[_url_key(url)] = (title or "", desc or "")
        fetched = datetime.now(UTC).replace(tzinfo=None)
        for hit, layer in merged:
            extra_title, extra_desc = enriched.get(_url_key(hit.url), ("", ""))
            title = hit.title or extra_title
            desc = hit.snippet or extra_desc
            if not title and not desc:
                continue
            result.candidates.append(Candidate(
                url=hit.url, title=(title or "")[:256],
                platform=platform_of(hit.url),
                excerpt=(desc or "")[:EXCERPT_CHARS],
                fetched_at=fetched, query_layer=layer,
            ))
        return result
    finally:
        if own_client:
            await client.aclose()


async def search_candidates(
    queries: list[dict[str, str]], *,
    timeout: float = SEARCH_TIMEOUT_SECONDS,
    client: httpx.AsyncClient | None = None,
) -> SearchResult:
    """检索通道分派：默认 SearXNG，`INSPIRATION_SEARCH_PROVIDER=magpie` 才走旧路。

    失败**不回退**到另一条通道：searxng 故障就按 `errors` 上报，闸门走 unknown
    （fail-closed）。回滚只认显式配置。
    """
    if provider_name() == "magpie":
        return await _search_candidates_magpie(queries, timeout=timeout, client=client)
    return await _search_candidates_searxng(queries, timeout=timeout, client=client)


async def _search_candidates_magpie(
    queries: list[dict[str, str]], *,
    timeout: float = SEARCH_TIMEOUT_SECONDS,
    client: httpx.AsyncClient | None = None,
) -> SearchResult:
    """magpie web_search 旧路（`INSPIRATION_SEARCH_PROVIDER=magpie` 才走）。

    6 查询 → URL → 标题/≤300 字简介；单查询失败记 error，不中断其余。
    """
    result = SearchResult()
    search = _resolve_search_llm()
    if search is None:
        result.errors.append("no_search_llm")
        return result
    own_client = client is None
    if client is None:
        client = httpx.AsyncClient(timeout=timeout, follow_redirects=True)
    sem = asyncio.Semaphore(QUERY_CONCURRENCY)
    per_query: list[list[str]] = []

    async def _one(q: dict[str, str]) -> list[str]:
        async with sem:
            t0 = time.monotonic()
            from .collect import count_web_search_calls, extract_search_urls
            calls = 0
            retried = False
            try:
                # W289：网关没有独立搜索接口，搜索仍由模型发起。强指令 + required
                # 把「先调 web_search」变成硬约束；实测 3/3 触发（旧长查询 0/1）。
                payload = await _call_web_search(
                    client, search, q["query"], timeout=timeout,
                    instructions=SEARCH_INSTRUCTIONS, force_search=True,
                )
                calls = count_web_search_calls(payload)
                if calls == 0:
                    # 残余失败（模型仍直接作答）只重试 1 次，用「检索：」任务句重发
                    retried = True
                    payload = await _call_web_search(
                        client, search, f"检索：{q['query']}", timeout=timeout,
                        instructions=SEARCH_INSTRUCTIONS, force_search=True,
                    )
                    calls = count_web_search_calls(payload)
                terms = _search_call_queries(payload)
                tokens = int((payload.get("usage") or {}).get("total_tokens") or 0)
                if calls == 0:
                    # 关键：不能记成 ok + result_count=0 —— 那会被读成「搜了没结果」
                    msg = f"{q['layer']}:no_tool_call"
                    result.no_tool_calls += 1
                    result.errors.append(msg)
                    result.queries.append({
                        "layer": q["layer"], "query": q["query"], "ok": False,
                        "result_count": 0, "web_search_calls": 0, "retried": retried,
                        "tokens": tokens,
                        "latency_ms": int((time.monotonic() - t0) * 1000),
                        "error": msg,
                    })
                    return []
                raw_urls = extract_search_urls(payload)
                urls = raw_urls[:QUERY_TOP_N]
                result.queries.append({
                    "layer": q["layer"], "query": q["query"], "ok": True,
                    "result_count": len(urls), "raw_result_count": len(raw_urls),
                    "web_search_calls": calls,
                    "search_terms": terms, "retried": retried, "tokens": tokens,
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                })
                return urls
            except Exception as e:  # noqa: BLE001
                msg = f"{q['layer']}:{type(e).__name__}:{str(e)[:80]}"
                result.errors.append(msg)
                result.queries.append({
                    "layer": q["layer"], "query": q["query"], "ok": False,
                    "result_count": 0, "web_search_calls": calls, "retried": retried,
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                    "error": msg,
                })
                return []

    try:
        gathered = await asyncio.gather(*[_one(q) for q in queries])
        per_query = [list(x) for x in gathered]
    finally:
        if own_client:
            await client.aclose()

    # 轮转合并，保证每个查询都有代表进入前 10
    merged: list[str] = []
    seen: set[str] = set()
    for slot in range(QUERY_TOP_N):
        for urls in per_query:
            if slot >= len(urls):
                continue
            key = _url_key(urls[slot])
            if key not in seen:
                seen.add(key)
                merged.append(urls[slot])
    merged = merged[:CANDIDATE_LIMIT]
    if not merged:
        return result
    # 补抓标题/简介（复用采集层的并发+预算，单 URL 失败回退空）
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as c2:
        enriched = await _enrich_urls(c2, merged)
    fetched = datetime.now(UTC).replace(tzinfo=None)
    seen_keys: set[str] = set()
    for url, title, desc in enriched:
        if not title and not desc:
            continue
        key = _url_key(url)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        result.candidates.append(Candidate(
            url=url, title=(title or "")[:256],
            platform=platform_of(url),
            excerpt=(desc or "")[:EXCERPT_CHARS],
            fetched_at=fetched, query_layer="",
        ))
    return result


# ---------------------------------------------------------------------------
# LLM：抽取 + 判定
# ---------------------------------------------------------------------------

#: W447：抽取器输出预算。实测本机 `group/book` 的 reasoning 会把 1200 吃满
#: （12-31 05:03 `schema=OriginalityElements finish_reason=length max_tokens=1200
#: tok_c=1200 resp_chars=298`），一次正常的六要素抽取直接失败 → 整条检查 unknown。
#: 六要素 JSON 本身只有几百字符，给 4000 才装得下「思考 + 正文」，升档上限 8000。
EXTRACT_MAX_TOKENS = 4000
EXTRACT_MAX_TOKENS_CEILING = 8000
#: 判定器预算：候选越多要引的 quote 越多，沿用 2000+200*n（实测未截断，不改平均成本），
#: 真截断时升到 `max(JUDGE_MAX_TOKENS_CEILING, 2*本次预算)`，保证至少翻倍。
JUDGE_MAX_TOKENS_BASE = 2000
JUDGE_MAX_TOKENS_PER_CANDIDATE = 200
JUDGE_MAX_TOKENS_CEILING = 6000


async def _chat_structured_escalating(
    llm: Any, prompt: str, schema: Any, *, system_prompt: str,
    temperature: float, max_tokens: int, ceiling: int, label: str,
    **kwargs: Any,
):
    """W447：结构化调用统一预算路径——**截断时升档重试一次**，仍截断才抛。

    截断是「预算不够」不是「内容不合格」：同一个 prompt 再发一次还会再截断，
    所以升档时 prompt 一个字不改、也不追加纠正段。升档后仍截断 → 抛
    `LLMTruncatedError`，由调用方走原有回退（抽取 → 本地要素；判定 →
    `judge_failed` → `unknown`），截断本身不再直接变成 unknown。
    """
    budget = int(max_tokens)
    for attempt in (1, 2):
        try:
            return await llm.chat_structured(
                prompt, schema, system_prompt=system_prompt,
                temperature=temperature, max_tokens=budget, **kwargs,
            )
        except LLMTruncatedError as e:
            if attempt == 2:
                raise
            logger.warning(
                "[originality] %s 输出被截断（max_tokens=%d tok_c=%d resp_chars=%d），"
                "升档到 %d 重试一次",
                label, budget, int(getattr(e, "tokens_out", 0) or 0),
                int(getattr(e, "resp_chars", 0) or 0), int(ceiling),
            )
            budget = int(ceiling)
    raise AssertionError("unreachable")


EXTRACT_SYSTEM = (
    "你是网文/短剧的剧情要素抽取器。只根据给定简介提取六要素，不改写、不扩写；"
    "每个字段用一句不超过 40 字的客观描述；没有依据就留空。"
    "不要输出作品标题、作者名或链接。"
)

JUDGE_SYSTEM = (
    "你是原创性复核员。给定一个作品六要素和检索候选（仅标题/平台/≤300 字简介），"
    "判断候选是否与给定作品共享实质性要素。只允许引用候选简介里逐字出现的句子；"
    "引用必须能支撑对应要素，否则不要计该要素。宁缺毋滥。"
)


def _short_item(item: Any) -> dict[str, Any]:
    return {
        "title": str(_item_get(item, "title", "") or ""),
        "logline": str(_item_get(item, "logline", "") or "")[:300],
        "theme": str(_item_get(item, "theme", "") or "")[:300],
        "genre_major": str(_item_get(item, "genre_major", "") or ""),
        "genre_minor": str(_item_get(item, "genre_minor", "") or ""),
        "protagonist": _json_load(_item_get(item, "protagonist_json", "{}")),
    }


async def extract_elements(item: Any, *, llm: Any | None = None,
                           model: str = "") -> tuple[OriginalityElements, str]:
    """LLM 抽要素；失败回退本地确定性抽取。返回 (elements, error)。"""
    fallback = local_elements(item)

    if llm is None:
        try:
            llm = get_llm()
        except Exception as e:  # noqa: BLE001
            return fallback, f"no_llm:{type(e).__name__}"
    prompt = (
        "从下面作品资料抽取六要素，输出 JSON 字段："
        "title_core/protagonist_identity/core_conflict/world_rule/key_prop/"
        "unique_combination/proper_nouns/era。\n\n"
        + json.dumps(_short_item(item), ensure_ascii=False)
    )
    extra = {"model": model} if model else {}
    try:
        out = await _chat_structured_escalating(
            llm, prompt, OriginalityElements, system_prompt=EXTRACT_SYSTEM,
            temperature=0, max_tokens=EXTRACT_MAX_TOKENS,
            ceiling=EXTRACT_MAX_TOKENS_CEILING, label="要素抽取器", **extra,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("[originality] 要素抽取失败 item=%s: %s", _item_get(item, "id"), e)
        return fallback, f"extract_failed:{type(e).__name__}"
    got = out if isinstance(out, OriginalityElements) else OriginalityElements(**dict(out))
    # 空字段用本地值补齐；但任何字段为空不算失败
    for name in ("title_core", "protagonist_identity", "core_conflict",
                 "world_rule", "key_prop", "unique_combination", "era"):
        if not getattr(got, name, "") and getattr(fallback, name, ""):
            setattr(got, name, getattr(fallback, name))
    if not got.proper_nouns:
        got.proper_nouns = fallback.proper_nouns
    if not any(getattr(got, n, "") for n in (
            "protagonist_identity", "core_conflict", "world_rule", "key_prop",
            "unique_combination")):
        return fallback, "extract_empty"
    return got, ""


def _bigram_coverage(needle: Any, haystack: Any) -> float:
    """needle 的 2-gram 有多少出现在 haystack（长摘录里找短要素短语）。"""
    ga, gb = _bigrams(normalize_text(needle)), _bigrams(normalize_text(haystack))
    if not ga:
        return 0.0
    return len(ga & gb) / len(ga)


def _candidate_overlap(elements: OriginalityElements, cand: Candidate) -> int:
    text = f"{cand.title} {cand.excerpt}"
    count = 0
    for value in _element_pairs(elements).values():
        if not value:
            continue
        na, nb = normalize_text(value), normalize_text(text)
        seq = difflib.SequenceMatcher(None, na, nb).ratio()
        if seq >= 0.55 or _bigram_coverage(value, text) >= 0.60:
            count += 1
    return count


def _excerpt_is_rich(cand: Candidate) -> bool:
    """候选简介是否含实质内容（而非平台样板），判定才有 quote 可引。"""
    text = str(getattr(cand, "excerpt", "") or "")
    if len(text) < RICH_EXCERPT_MIN:
        return False
    return not any(mark in text for mark in _RICH_BOILERPLATE)


def _candidates_for_judge(
    elements: OriginalityElements, usable: list[Candidate],
) -> list[Candidate]:
    """W289：选出交给 LLM 判定的候选。

    - 词面 ≥2 要素重合的照旧送判；
    - 标题（去站点后缀/章节尾巴后）≥`ROUTE_TITLE_RATIO` 的也送判：改名/换皮搬的
      作品在 40–60 字要素长句上几乎不可能有词面重合，原 0.85 门槛会把它们永远
      挡在判定之外（实测同名作品被后缀稀释后只有 0.48）；
    - 排名前 `ROUTE_RICH_TOP` 且简介有实质内容的也送判：判定的 high 结论必须逐字
      quote 简介，样板简介（`QQ阅读提供…在线阅读服务`）无论如何都引不出证据。
    这里只影响「判定看得见哪些证据」，判定门槛不变（≥3 blocked / 2 review / 逐字 quote）。
    """
    wants: list[Candidate] = []
    title_hit = False
    for idx, cand in enumerate(usable):
        sim = title_similarity(elements.title_core, candidate_title(cand.title))
        hit = sim >= ROUTE_TITLE_RATIO
        if hit:
            title_hit = True
        if (_candidate_overlap(elements, cand) >= REVIEW_ELEMENT_COUNT
                or hit
                or idx < FULLTEXT_ROUTE_TOP          # 前 2 名一律送判（W292：会抓正文）
                or (idx < ROUTE_RICH_TOP and _excerpt_is_rich(cand))):
            wants.append(cand)
    # W292：标题命中说明「确实搜到了同源作品」，把第 4–6 名也交给判定（强信号、
    # 不抓正文，成本≈+1 次判定调用）；没有标题命中时不扩，避免白烧判定预算。
    if title_hit:
        for idx in range(ROUTE_RICH_TOP, TITLE_EXTRA_TOP):
            if idx < len(usable) and usable[idx] not in wants:
                wants.append(usable[idx])
    return wants


def _needs_fulltext(elements: OriginalityElements, cand: Candidate, idx: int) -> bool:
    """W292：排名前 2 或标题命中（去后缀后 ≥0.5）的候选才值得抓正文。"""
    if idx < FULLTEXT_ROUTE_TOP:
        return True
    return title_similarity(
        elements.title_core, candidate_title(cand.title)
    ) >= ROUTE_TITLE_RATIO


async def fetch_fulltexts(urls: list[str], *,
                          min_interval: float = FULLTEXT_MIN_INTERVAL,
                          timeout: float = FULLTEXT_TIMEOUT_SECONDS,
                          ) -> dict[str, Any]:
    """串行抓多个候选正文（本函数自己就是节流器：一次一个、间隔 ≥1.5s）。

    **正文不返回给调用方以外的地方**：本函数不写盘、不写库、不 logger 输出正文。
    """
    from .fulltext import fetch_candidate_text  # 延迟导入，避免循环依赖
    out: dict[str, Any] = {}
    client_timeout = httpx.Timeout(timeout + 5.0)
    async with httpx.AsyncClient(follow_redirects=True, timeout=client_timeout) as client:
        for url in urls:
            out[url] = await fetch_candidate_text(
                url, client=client, min_interval=min_interval, timeout=timeout,
            )
    return out


def _judge_ready(
    elements: OriginalityElements, wants: list[Candidate],
    evidence: dict[str, dict[str, str]],
) -> list[Candidate]:
    """W292：抓不到正文、简介又是样板/无词面重合的候选不送判。

    「前 2 名一律送判」是为了让抓到的正文有用；若正文没抓到、摘要也不是实质简介
    （`<300 字` 或样板话术）且与要素无 ≥2 词面重合，这种候选没有任何可逐字引用
    的剧情文本，送判只会多花 token 而结论必然 0 命中——直接退回摘要层不判。
    只要摘要够厚、或标题命中（强信号）、或拿到了正文，就照常送去判定。
    """
    ready: list[Candidate] = []
    for cand in wants:
        ev = evidence.get(cand.url) or {}
        if ev.get("evidence") == EVIDENCE_FULLTEXT:
            ready.append(cand)
            continue
        if _candidate_overlap(elements, cand) >= REVIEW_ELEMENT_COUNT:
            ready.append(cand)
            continue
        if title_similarity(
            elements.title_core, candidate_title(cand.title)
        ) >= ROUTE_TITLE_RATIO:
            ready.append(cand)
            continue
        if _excerpt_is_rich(cand):
            ready.append(cand)
    return ready

async def _prepare_evidence(
    elements: OriginalityElements, usable: list[Candidate],
    wants: list[Candidate], *, fetch: bool = True,
    fetcher: Callable[[list[str]], Any] | None = None,
) -> tuple[dict[str, dict[str, str]], dict[str, int]]:
    """给每个送判候选准备证据文本：(摘要 → 可抓就升级为正文)。"""
    stats = {"fulltext": 0, "snippet": 0, "fetch_blocked": 0, "too_short": 0,
             "robots_disallow": 0, "error": 0}
    evidence: dict[str, dict[str, str]] = {
        c.url: {"text": c.excerpt, "evidence": EVIDENCE_SNIPPET} for c in wants
    }
    if not fetch or not wants:
        stats["snippet"] = len(wants)
        return evidence, stats
    idx_of = {c.url: i for i, c in enumerate(usable)}
    fetchable = [
        c for c in wants
        if _needs_fulltext(elements, c, idx_of.get(c.url, TITLE_EXTRA_TOP))
    ]
    outcomes: dict[str, Any] = {}
    if fetchable:
        try:
            outcomes = await (fetcher or fetch_fulltexts)([c.url for c in fetchable])
        except Exception as e:  # noqa: BLE001 - 抓正文失败绝不打断判定
            logger.info("[inspiration] fulltext_failed %s", type(e).__name__)
            outcomes = {}
    for cand in fetchable:
        out = outcomes.get(cand.url) if isinstance(outcomes, dict) else None
        if out is None:
            stats["error"] += 1
            continue
        if getattr(out, "ok", False) and getattr(out, "text", ""):
            evidence[cand.url] = {
                "text": out.text, "evidence": EVIDENCE_FULLTEXT,
                "fetch": str(getattr(out, "reason", "ok")),
            }
            stats["fulltext"] += 1
            continue
        reason = str(getattr(out, "reason", "error") or "error")
        if reason not in stats:
            reason = "error"
        stats[reason] += 1
    stats["snippet"] = sum(
        1 for v in evidence.values() if v["evidence"] == EVIDENCE_SNIPPET
    )
    return evidence, stats


def _fetch_note(stats: dict[str, int]) -> str:
    """把「正文/摘要」构成写进证据 error（不含正文，仅计数）。"""
    if not stats:
        return ""
    full = int(stats.get("fulltext") or 0)
    snip = int(stats.get("snippet") or 0)
    if full + snip == 0:
        return ""
    note = f"evidence=fulltext:{full}/snippet:{snip}"
    blocked = int(stats.get("fetch_blocked") or 0)
    short = int(stats.get("too_short") or 0)
    robots = int(stats.get("robots_disallow") or 0)
    err = int(stats.get("error") or 0)
    extras = [f"{k}:{v}" for k, v in
              (("fetch_blocked", blocked), ("too_short", short),
               ("robots_disallow", robots), ("fetch_error", err)) if v]
    if extras:
        note += "；" + " ".join(extras)
    return note


def _judge_prompt(elements: OriginalityElements, candidates: list[Candidate],
                   evidence: dict[str, dict[str, str]] | None = None) -> str:
    """判定 prompt；`evidence` 给出每个候选实际使用的证据（正文或摘要）。"""
    evidence = evidence or {}
    rows = []
    for c in candidates:
        item = evidence.get(c.url) or {}
        kind = str(item.get("evidence") or EVIDENCE_SNIPPET)
        text = str(item.get("text") or c.excerpt or "")
        limit = FULLTEXT_CHARS if kind == EVIDENCE_FULLTEXT else EXCERPT_CHARS
        rows.append({
            "url": c.url, "title": c.title, "platform": c.platform,
            "evidence": kind, "text": text[:limit],
        })
    payload = {"elements": _element_pairs(elements), "candidates": rows}
    return (
        "判断下列候选是否与给定作品共享实质性要素。每个候选输出：url、title、"
        "matched_elements（仅 E1/E3/E4/E5/E6）、evidence（element+quote，quote 必须逐字"
        "来自该候选的 text 字段）、risk（high/medium/low）、reason。"
        "text 是候选正文节选（evidence=fulltext）或平台摘要（evidence=snippet），"
        "两种都只允许逐字引用，不得改写或拼接。没有实质重合就返回低风险。\n\n"
        + json.dumps(payload, ensure_ascii=False)
    )


async def _judge_once(elements: OriginalityElements, candidates: list[Candidate],
                      llm: Any, model: str = "",
                      evidence: dict[str, dict[str, str]] | None = None) -> JudgeResult:
    extra = {"model": model} if model else {}
    prompt = _judge_prompt(elements, candidates, evidence)
    max_tokens = JUDGE_MAX_TOKENS_BASE + JUDGE_MAX_TOKENS_PER_CANDIDATE * len(candidates)
    # W447：真被截断才升档（至少翻倍），平均成本不涨
    ceiling = max(JUDGE_MAX_TOKENS_CEILING, max_tokens * 2)
    out = await _chat_structured_escalating(
        llm, prompt, JudgeResult, system_prompt=JUDGE_SYSTEM,
        temperature=0, max_tokens=max_tokens, ceiling=ceiling,
        label="判定器", **extra,
    )
    return out if isinstance(out, JudgeResult) else JudgeResult(**dict(out))


def _norm_quote(text: Any) -> str:
    return _WS_RE.sub("", str(text or "")).lower()


def verify_verdicts(result: JudgeResult, candidates: list[Candidate],
                    evidence: dict[str, dict[str, str]] | None = None,
                    ) -> list[dict[str, Any]]:
    """逐字校验：quote 不在「该候选实际证据文本」里 -> 该要素不计；未知 code 丢弃。

    W292：证据可能是抓到 2000 字正文（`evidence=fulltext`）或退回的摘要
    （`evidence=snippet`）；quote 只存 ≤200 字片段与来源 URL，正文本身不进证据行。
    """
    evidence = evidence or {}
    by_url = {c.url: c for c in candidates}
    verified: list[dict[str, Any]] = []
    for hit in result.candidates:
        cand = by_url.get(hit.url) or next(
            (c for c in candidates if c.title and c.title == hit.title), None
        )
        if cand is None:
            continue
        item = evidence.get(cand.url) or {}
        kind = str(item.get("evidence") or EVIDENCE_SNIPPET)
        haystack = str(item.get("text") or cand.excerpt or "")
        valid: list[str] = []
        quotes: list[dict[str, str]] = []
        for ev in hit.evidence:
            code = str(ev.element or "").strip().upper()
            quote = str(ev.quote or "").strip()
            if code not in ELEMENT_CODES or not quote or len(quote) < 4:
                continue
            if _norm_quote(quote) not in _norm_quote(haystack):
                continue
            if code not in valid:
                valid.append(code)
            quotes.append({"element": code, "quote": quote[:QUOTE_MAX_CHARS]})
        verified.append({
            "url": cand.url, "title": cand.title, "platform": cand.platform,
            "matched_elements": valid, "evidence": quotes,
            "evidence_source": kind,
            "risk": str(hit.risk or "").lower(), "reason": str(hit.reason or "")[:200],
        })
    return verified


@dataclass
class JudgeOutcome:
    """一次判定的完整结果（含证据构成统计，供证据行与报告核账）。"""

    verified: list[dict[str, Any]] = field(default_factory=list)
    judge_ok: bool = True
    inconsistent: bool = False
    error: str = ""
    fetch_stats: dict[str, int] = field(default_factory=dict)
    wants: list[Candidate] = field(default_factory=list)


async def _run_judge(
    elements: OriginalityElements, usable: list[Candidate], *,
    llm: Any | None = None, model: str = "", fetch_fulltext: bool = True,
    fetcher: Callable[[list[str]], Any] | None = None,
) -> JudgeOutcome:
    """路由候选 ->（可选）抓正文 -> 连判两次 + 逐字校验。

    W292：判定器只在意「证据够不够引用」。抓正文失败不降级整体结论，只把该候选退回
    ≤300 字摘要；结论本身该怎么判还怎么判（不因抓不到而放行）。
    """
    wants = _candidates_for_judge(elements, usable)
    if not wants:
        return JudgeOutcome(verified=[], fetch_stats={}, wants=[])
    evidence, stats = await _prepare_evidence(
        elements, usable, wants, fetch=fetch_fulltext, fetcher=fetcher,
    )
    wants = _judge_ready(elements, wants, evidence)
    if not wants:
        # 没有任何候选具备可逐字引用的证据：判定给不出 quote，结论只能是 passed/low
        return JudgeOutcome(verified=[], fetch_stats=stats, wants=[])
    if llm is None:
        try:
            llm = get_llm()
        except Exception as e:  # noqa: BLE001
            return JudgeOutcome(verified=[], judge_ok=False,
                                error=f"no_llm:{type(e).__name__}",
                                fetch_stats=stats, wants=wants)
    try:
        first = await _judge_once(elements, wants, llm, model, evidence=evidence)
        second = await _judge_once(elements, wants, llm, model, evidence=evidence)
        v1 = verify_verdicts(first, wants, evidence)
        v2 = verify_verdicts(second, wants, evidence)
    except Exception as e:  # noqa: BLE001
        return JudgeOutcome(verified=[], judge_ok=False,
                            error=f"judge_failed:{type(e).__name__}",
                            fetch_stats=stats, wants=wants)
    result = JudgeOutcome(verified=v1, fetch_stats=stats, wants=wants)
    if _verdict_signature(v1) != _verdict_signature(v2):
        result.inconsistent = True
        result.error = "judge_inconsistent"
    return result


def _verdict_signature(rows: list[dict[str, Any]]) -> tuple:
    return tuple(sorted(
        (r["url"], tuple(sorted(r["matched_elements"])))
        for r in rows if r.get("matched_elements")
    ))


def decide_status(verified: list[dict[str, Any]], *, judge_ok: bool,
                  candidate_count: int, search_ok: bool,
                  inconsistent: bool = False) -> tuple[str, str, float]:
    """规则表：返回 (status, risk_level, score)。

    high 必须有 ≥3 个自有 quote 的有效要素；只有 2 个要素 -> review；
    候选不足/检索失败/判定失败 -> unknown（不放行）。
    """
    if not search_ok or candidate_count < MIN_USABLE_CANDIDATES or not judge_ok:
        return "unknown", "unknown", 0.0
    best_high = 0
    best_mid = 0
    for row in verified:
        n = len(row.get("matched_elements") or [])
        if n >= HIGH_ELEMENT_COUNT:
            best_high = max(best_high, n)
        elif n >= REVIEW_ELEMENT_COUNT:
            best_mid = max(best_mid, n)
    if best_high >= HIGH_ELEMENT_COUNT:
        if inconsistent:
            return "review", "medium", float(best_high)
        return "blocked", "high", float(best_high)
    if best_mid >= REVIEW_ELEMENT_COUNT:
        return "review", "medium", float(best_mid)
    return "passed", "low", 0.0


# ---------------------------------------------------------------------------
# 证据落库与复用
# ---------------------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _jdump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


async def latest_check(s, item_id: int):
    from ...db.models import InspirationOriginalityCheck
    res = await s.execute(
        select(InspirationOriginalityCheck)
        .where(InspirationOriginalityCheck.item_id == int(item_id),
               InspirationOriginalityCheck.is_current.is_(True))
        .order_by(InspirationOriginalityCheck.id.desc())
        .limit(1)
    )
    return res.scalar_one_or_none()


def check_reusable(check: Any, current_hash: str, *, now: datetime | None = None,
                   hours: int = REUSE_HOURS) -> bool:
    """当前证据是否可复用：同一要素版本 + 同一判定模板 + 有效期内。

    W283：必须同时满足 `elements_hash` 未变、`prompt_version` 等于当前
    `PROMPT_VERSION`（换了判定模板就要重判）、且在 `hours` 小时内。任一字段缺失
    （老证据 / 人工证据）都不复用，fail-safe 走重检。
    """
    if check is None or not getattr(check, "is_current", False):
        return False
    if str(getattr(check, "elements_hash", "") or "") != current_hash:
        return False
    if str(getattr(check, "prompt_version", "") or "") != PROMPT_VERSION:
        return False
    checked = getattr(check, "checked_at", None)
    if checked is None:
        return False
    now = now or _now()
    return now - checked <= timedelta(hours=hours)


# ---------------------------------------------------------------------------
# W272：人工结论优先级 + 只升不降
# ---------------------------------------------------------------------------
#: 证据表没有 source 列（W272 不加 schema）。沿用三条既有可辨识标记，
#: 任一成立即视为人工结论：① model="w250-manual"（mark_originality_risk.py 写入）；
#: ② gate_scope="manual"（人工直写证据的约定）；③ hits_json 任一行 manual=true。
MANUAL_MODEL = "w250-manual"

#: 状态强弱序：自动重检只允许往上走。unknown 排在 review 之后（没检查完成不放行），
#: blocked 最高（人工/库内要素命中都是硬结论）。
STATUS_SEVERITY = {"passed": 0, "review": 1, "unknown": 2, "blocked": 3}


def status_severity(status: Any) -> int:
    """状态强弱；无法识别一律按 unknown（fail-closed）。"""
    return STATUS_SEVERITY.get(str(status or "").strip(),
                               STATUS_SEVERITY["unknown"])


def is_manual_check(check: Any) -> bool:
    """这条证据是否人工来源（来源标记见 MANUAL_MODEL 注释）。"""
    if check is None:
        return False
    model = str(getattr(check, "model", "") or "").strip().lower()
    if model == MANUAL_MODEL or model.endswith("-manual"):
        return True
    if str(getattr(check, "gate_scope", "") or "").strip() == "manual":
        return True
    try:
        hits = json.loads(str(getattr(check, "hits_json", "") or "[]"))
    except (TypeError, ValueError):
        return False
    return isinstance(hits, list) and any(
        isinstance(h, dict) and bool(h.get("manual")) for h in hits
    )


# ---------------------------------------------------------------------------
# W295：机器 passed 需人工确认（产品口径，见 README「机器 passed 人工确认」）
# ---------------------------------------------------------------------------
#: 机器产出的 gate_scope（人工证据另有 manual 标记，is_manual_check 可辨）
MACHINE_SCOPES = frozenset({"auto", "recheck", "item", "project"})

#: `error` 里的证据构成（`_fetch_note` 写入：evidence=fulltext:N/snippet:M）
_EVIDENCE_BASIS_RE = re.compile(r"evidence=fulltext:(\d+)/snippet:(\d+)")


def parse_evidence_basis(check: Any) -> dict[str, int] | None:
    """证据构成：正文/摘要各几条。解析不到返回 None（不报错、不加表列）。

    优先读 `error` 里的 `evidence=fulltext:N/snippet:M`（`_fetch_note` 写入）；
    旧证据没有这串时回退 `hits_json` 的 `evidence_source` 计数。
    """
    if check is None:
        return None
    matched = _EVIDENCE_BASIS_RE.search(str(getattr(check, "error", "") or ""))
    if matched:
        return {"fulltext": int(matched.group(1)), "snippet": int(matched.group(2))}
    try:
        hits = json.loads(str(getattr(check, "hits_json", "") or "[]"))
    except (TypeError, ValueError):
        return None
    if not isinstance(hits, list):
        return None
    full = snip = 0
    seen_source = False
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        source = str(hit.get("evidence_source", "") or "").strip().lower()
        if source == "fulltext":
            full += 1
            seen_source = True
        elif source == "snippet":
            snip += 1
            seen_source = True
    return {"fulltext": full, "snippet": snip} if seen_source else None


def title_collision_info(check: Any) -> dict[str, Any] | None:
    """check 级结构化撞名块：`{count, summary, items}`（没撞名返回 None）。

    `summary` 就是给人看的那句话（`同名作品：<标题>（<平台>）`），前端直接渲染，
    不用再从 `error` 里的 `title_collision:...` 诊断串解析。
    """
    rows = title_collision_rows(check)
    if not rows:
        return None
    return {
        "count": len(rows),
        "summary": title_collision_summary(rows),
        "items": rows,
    }


def machine_passed(check: Any) -> bool:
    """这条证据是否是「机器判 passed」（非人工来源）。"""
    if check is None:
        return False
    if str(getattr(check, "status", "") or "").strip() != "passed":
        return False
    scope = str(getattr(check, "gate_scope", "") or "").strip().lower()
    if scope and scope not in MACHINE_SCOPES:
        return False
    return not is_manual_check(check)


def _effective_severity(check: Any, item_status: str) -> int | None:
    """条目状态与当前证据里更强的一个（unchecked 视为无下限）。"""
    item_severity = STATUS_SEVERITY.get(str(item_status or "").strip())
    check_severity = (
        STATUS_SEVERITY.get(str(getattr(check, "status", "") or "").strip())
        if check is not None else None
    )
    if item_severity is None:
        return check_severity
    if check_severity is None:
        return item_severity
    return max(item_severity, check_severity)


def machine_pass_confirm_required(
    check: Any, item_status: str = "", *, enabled: bool = True,
) -> bool:
    """**创造入口**是否必须人工确认（W295）：只有「有效结论 passed + 机器来源」。

    - 有效结论不是 passed（含 blocked/review/unknown/unchecked 下限更高时）→ False，
      各自走原有门，不要用这个开关顶替；
    - 人工来源的 passed → False（人工已经确认过）；
    - 机器来源的 passed → True（`enabled=False` 时回退旧口径直接放行）。
    """
    if not enabled:
        return False
    if check is None:
        return False
    if _effective_severity(check, item_status) != STATUS_SEVERITY["passed"]:
        return False
    return machine_passed(check)


def needs_human_confirm(
    check: Any, item_status: str = "", *, enabled: bool = True,
) -> bool:
    """**payload** 的 `needs_human_confirm`（W295 派单口径）：

    - 有效结论 `review` → True（本来就必须人工放行，与开关无关）；
    - 有效结论 `passed` 且机器来源 → True（`enabled=False` 回退旧口径为 False）；
    - 人工来源的 passed → False（人工已确认过）；
    - `blocked` / `unknown` / `unchecked` / 无证据 → False（各自走各自的门）。
    """
    effective = _effective_severity(check, item_status)
    if effective is None:
        return False
    if effective == STATUS_SEVERITY["review"]:
        return True
    if effective != STATUS_SEVERITY["passed"]:
        return False
    return bool(enabled) and machine_passed(check)


async def latest_manual_check(s, item_id: int):
    """最近一条人工证据（**不要求 is_current**）。

    W272：人工结论是下限，不因曾被机器证据误覆盖而失效。按 id 倒序扫最近 200 条，
    人工标记基本都在最前面（每条 item 的检查次数是几十量级）。
    """
    from ...db.models import InspirationOriginalityCheck
    res = await s.execute(
        select(InspirationOriginalityCheck)
        .where(InspirationOriginalityCheck.item_id == int(item_id))
        .order_by(InspirationOriginalityCheck.id.desc())
        .limit(200)
    )
    for row in res.scalars().all():
        if is_manual_check(row):
            return row
    return None


async def restore_manual_verdict(s, item: Any, manual: Any) -> None:
    """事故脏数据修复：人工结论被自动证据覆盖成 not current 时恢复人工为唯一 current。"""
    from ...db.models import InspirationOriginalityCheck
    changed = False
    if not bool(getattr(manual, "is_current", False)):
        rows = (await s.execute(
            select(InspirationOriginalityCheck).where(
                InspirationOriginalityCheck.item_id == int(item.id),
                InspirationOriginalityCheck.is_current.is_(True),
            )
        )).scalars().all()
        for row in rows:
            row.is_current = False
            changed = True
        manual.is_current = True
        changed = True
    want = str(getattr(manual, "status", "") or "")
    if str(getattr(item, "originality_status", "") or "") != want:
        item.originality_status = want
        item.updated_at = _now()
        changed = True
    if changed:
        await s.commit()


async def _persist_check(
    s, item: Any, *, gate_scope: str, status: str, risk: str, score: float,
    elements: OriginalityElements, hash_value: str, queries: list[dict],
    hits: list[dict], model: str, latency_ms: int, error: str = "",
    floor_status: str = "", floor_check_id: int | None = None,
):
    """落一条证据。

    W272 floor：本次结论弱于下限（人工结论/同要素的既有结论）时，**不改有效状态**，
    只追加一条 is_current=0 的追溯行，并返回下限那条证据——闸门按有效状态判定。
    """
    from ...db.models import InspirationOriginalityCheck
    floor_row = None
    if floor_status and floor_check_id:
        floor_row = await s.get(InspirationOriginalityCheck, int(floor_check_id))
    shadow = bool(floor_row is not None and floor_status) and (
        status_severity(status) <= status_severity(floor_status)
    )
    if shadow:
        row = InspirationOriginalityCheck(
            item_id=int(item.id), gate_scope=gate_scope, checked_at=_now(),
            status=status, risk_level=risk, score=score, elements_hash=hash_value,
            elements_json=_jdump(elements.model_dump()),
            queries_json=_jdump(queries), hits_json=_jdump(hits),
            model=model or None, prompt_version=PROMPT_VERSION,
            latency_ms=int(latency_ms), cost_cny=None,
            error=(f"shadow: live={status}/{risk}，人工结论={floor_status} 优先，"
                   f"自动重检不降级；" + (error or ""))[:1000],
            is_current=False,
        )
        s.add(row)
        if not bool(getattr(floor_row, "is_current", False)):
            # 事故脏数据：下限那条曾被人误覆盖成 not current → 一并恢复
            current_rows = (await s.execute(
                select(InspirationOriginalityCheck).where(
                    InspirationOriginalityCheck.item_id == int(item.id),
                    InspirationOriginalityCheck.is_current.is_(True),
                )
            )).scalars().all()
            for cur in current_rows:
                cur.is_current = False
            floor_row.is_current = True
        item.originality_status = floor_status
        item.updated_at = _now()
        await s.flush()
        await s.commit()
        return floor_row
    # 同一 item 只保留一条 current
    old = await s.execute(
        select(InspirationOriginalityCheck).where(
            InspirationOriginalityCheck.item_id == int(item.id),
            InspirationOriginalityCheck.is_current.is_(True),
        )
    )
    for old_row in old.scalars().all():
        old_row.is_current = False
    row = InspirationOriginalityCheck(
        item_id=int(item.id), gate_scope=gate_scope, checked_at=_now(),
        status=status, risk_level=risk, score=score,
        elements_hash=hash_value,
        elements_json=_jdump(elements.model_dump()),
        queries_json=_jdump(queries), hits_json=_jdump(hits),
        model=model or None, prompt_version=PROMPT_VERSION,
        latency_ms=int(latency_ms), cost_cny=None,
        error=(error[:1000] or None), is_current=True,
    )
    s.add(row)
    item.originality_status = status
    item.updated_at = _now()
    await s.flush()
    # 证据必须落库后再抛 409：否则 gate_item 拒绝时 session 回滚，命中证据消失，
    # 详情页/复核没有可看的 check。这里单独 commit 不依赖调用方后续事务。
    await s.commit()
    return row


_ELEMENT_FIELD = {
    "E1": "protagonist_identity", "E3": "core_conflict",
    "E4": "world_rule", "E5": "key_prop", "E6": "unique_combination",
}


async def _library_elements_hits(s, item: Any, elements: OriginalityElements) -> list[dict]:
    """库内要素通道 ≥3：直接返回命中证据；标题/文本通道不在此判死。"""
    from ...db.models import InspirationItem
    rows = (await s.execute(
        select(InspirationItem).where(InspirationItem.id != int(item.id))
    )).scalars().all()
    matches = find_library_matches(item, rows, own_elements=elements)
    severe = [m for m in matches if "elements" in m.get("channels", [])]
    if not severe:
        return []
    out: list[dict] = []
    now = _now()
    for m in severe[:5]:
        prev = m.get("item")
        prev_elements = local_elements(prev)
        evidence = []
        for code in m.get("matched_elements") or []:
            field = _ELEMENT_FIELD.get(code)
            quote = str(getattr(prev_elements, field, "") or "") if field else ""
            evidence.append({"element": code, "quote": quote[:160]})
        out.append({
            "url": f"internal://inspiration/{m.get('item_id')}",
            "title": str(m.get("title") or ""), "platform": "library",
            "fetched_at": now.isoformat(), "matched_elements": m.get("matched_elements") or [],
            "evidence": evidence, "risk": "high",
            "reason": "库内要素重合 ≥3（未检索外部）", "source": "library",
        })
    return out


def _unknown_reason(usable_count: int, queries: list[dict], *,
                    planned: int = QUERY_COUNT, no_tool_calls: int = 0) -> str:
    """W288：把 unknown 的成因写进证据 error，便于界面与排查。

    格式 `insufficient_candidates:<可用候选数>/<检索返回的结果总数>`；后面附带
    零召回查询数（这次生产事故里 5/6 条查询召回 0，一眼能看出问题）。查询计划
    条数不足时另记 `query_plan_incomplete`。正常 unknown（检索/判定异常）由
    sr.errors / judge_err 自己带原因，这里只补「候选不足」这一类空错误。
    """
    parts: list[str] = []
    if usable_count < MIN_USABLE_CANDIDATES:
        total = sum(int(q.get("result_count") or 0) for q in queries)
        ok_rows = [q for q in queries if q.get("ok")]
        zero = sum(1 for q in ok_rows if int(q.get("result_count") or 0) == 0)
        parts.append(f"insufficient_candidates:{usable_count}/{total}")
        if queries:
            parts.append(f"zero_result_queries={zero}/{len(queries)}")
            # W289：与 zero_result 区分开——这些查询连 web_search 都没发起
            if no_tool_calls:
                parts.append(f"search_not_triggered={no_tool_calls}/{len(queries)}")
    if planned < QUERY_COUNT:
        parts.append(f"query_plan_incomplete:{planned}/{QUERY_COUNT}")
    return ";".join(parts)


def candidates_from_check(check: Any) -> int:
    """该证据对应的「可用外部候选数」（库内命中不算外部候选）。"""
    try:
        hits = json.loads(str(getattr(check, "hits_json", "") or "[]"))
    except (TypeError, ValueError):
        return 0
    if not isinstance(hits, list):
        return 0
    return sum(
        1 for h in hits
        if isinstance(h, dict) and str(h.get("source") or "") != "library"
    )


def _cached_hits(check: Any) -> list[dict[str, Any]]:
    """复用路径读库里存的证据行（hits_json）；解析失败当空，不抛。"""
    try:
        rows = json.loads(str(getattr(check, "hits_json", "") or "[]"))
    except (TypeError, ValueError):
        return []
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _cached_queries(check: Any) -> list[dict[str, Any]]:
    try:
        rows = json.loads(str(getattr(check, "queries_json", "") or "[]"))
    except (TypeError, ValueError):
        return []
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


async def check_item_originality(
    s, item: Any, *, gate_scope: str = "item", force: bool = False,
    refresh: bool = False,
    llm: Any | None = None, searcher: Callable[..., Any] | None = None,
    model: str = "", now: datetime | None = None,
    floor_status: str = "", floor_check_id: int | None = None,
    fetch_fulltext: bool = True,
    fetcher: Callable[[list[str]], Any] | None = None,
):
    """跑一次原创闸门：复用 -> 库内 -> 外部检索 -> LLM 判定 -> 证据落库。

    W272 `floor_status`：本次结论不得低于该状态（人工结论 / 同要素既有结论），
    低于时只写 is_current=0 的追溯证据，有效状态与返回的 check 保持下限那条。

    W288 `refresh`：显式重查时跳过复用，强制走一次完整检查（含外部检索）。
    仅供用户主动触发的重查入口使用；建项目闸门与自动检查一律走复用。
    """
    t0 = time.monotonic()
    elements, extract_err = await extract_elements(item, llm=llm, model=model)
    hash_value = elements_hash(elements)
    # W336：本条的作品名（灵感标题 + title_core），同名判定在复用/新检索两条路上都要过
    mine = own_titles(item, elements)
    # W283：不论 force，有效期内同要素/同模板的结论一律复用，不再发外部检索。
    # 生成后自动检查（gate_scope=auto）已把「生成时一次」的结论落库，建项目时直接
    # 复用它，避免同一条目一天内被查两次。`force` 只保留 API 兼容语义（原来它顺带
    # 表示「强制重查」，该行为随本单收掉；结论过期/要素变化/换模板仍会重跑）。
    current = await latest_check(s, int(item.id))
    if refresh:
        logger.info(
            "[inspiration] originality_reuse_skipped_refresh item=%s check_id=%s "
            "scope=%s", int(item.id), int(getattr(current, "id", 0) or 0), gate_scope,
        )
    if not refresh and check_reusable(current, hash_value, now=now):
        # W272：复用也不能复用出「比人工结论更弱」的状态
        if not floor_status or status_severity(current.status) >= status_severity(
            floor_status
        ):
            # W336：复用路径也要过同名规则。W336 之前落的证据里没有这条硬信号，
            # 缓存命中同名的 passed/review 一律按新口径补一条 **append-only** 证据：
            # 不覆盖历史、不再发检索/LLM，下一次闸门/自动检查就按 review 走。
            cached_rows = title_collisions(mine, _cached_hits(current))
            cached_status = str(getattr(current, "status", "") or "")
            # 已经按新口径落过 review 的证据不再重复写（否则每次建项目试探都多一行）
            already_flagged = bool(
                cached_status == TITLE_COLLISION_STATUS
                and title_collision_rows(current)
            )
            if cached_rows and cached_status in ("passed", "review") and not already_flagged:
                flagged = _cached_hits(current)
                mark_title_collisions(flagged, cached_rows)
                # 保留老证据里的取证统计（徽标「正文/摘要」仍能算出来）
                old_err = str(getattr(current, "error", "") or "")
                _basis = _EVIDENCE_BASIS_RE.search(old_err)
                _note = title_collision_note(cached_rows)
                if _basis and _basis.group(0) not in _note:
                    _note = f"{_note}；{_basis.group(0)}"
                logger.info(
                    "[inspiration] originality_title_collision_on_reuse item=%s "
                    "check_id=%s live=%s hit_count=%s %s",
                    int(item.id), int(getattr(current, "id", 0) or 0),
                    current.status, len(cached_rows),
                    title_collision_note(cached_rows),
                )
                return await _persist_check(
                    s, item, gate_scope=gate_scope,
                    status=TITLE_COLLISION_STATUS, risk=TITLE_COLLISION_RISK,
                    score=TITLE_COLLISION_SCORE, elements=elements,
                    hash_value=hash_value, queries=_cached_queries(current),
                    hits=flagged,
                    model=str(getattr(current, "model", "") or model),
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    error=_note,
                    floor_status=floor_status, floor_check_id=floor_check_id,
                )
            checked_at = getattr(current, "checked_at", None)
            age_hours = (
                ((now or _now()) - checked_at).total_seconds() / 3600.0
                if checked_at is not None else -1.0
            )
            logger.info(
                "[inspiration] originality_reuse item=%s check_id=%s status=%s "
                "age_hours=%.1f hash=%s scope=%s",
                int(item.id), int(getattr(current, "id", 0) or 0),
                current.status, age_hours, hash_value[:8], gate_scope,
            )
            item.originality_status = current.status
            return current
        logger.info(
            "[inspiration] originality_reuse_skipped_floor item=%s check_id=%s "
            "live=%s floor=%s",
            int(item.id), int(getattr(current, "id", 0) or 0),
            current.status, floor_status,
        )
    if extract_err:
        # 抽取失败不拿本地残缺要素下结论：unknown，不放行
        return await _persist_check(
            s, item, gate_scope=gate_scope, status="unknown", risk="unknown",
            score=0.0, elements=elements, hash_value=hash_value,
            queries=[], hits=[], model=model,
            latency_ms=int((time.monotonic() - t0) * 1000), error=extract_err,
            floor_status=floor_status, floor_check_id=floor_check_id,
        )
    # 零成本库内检查（B1）：要素重合 ≥3 直接判重，不发起外部检索。
    # 标题/文本通道只作为候选证据，仍交给外部检索+LLM 复核（避免同名不同故事误杀）。
    # 外部检索那条路径另有 W336「同名硬信号」：标题归一化后一致/包含即 review，
    # 同理不用 blocked——blocked 在本闸门里没有放行通道（见 TITLE_COLLISION_STATUS）。
    library_hits = await _library_elements_hits(s, item, elements)
    if library_hits:
        return await _persist_check(
            s, item, gate_scope=gate_scope, status="blocked", risk="high",
            score=float(len(library_hits[0]["matched_elements"])),
            elements=elements, hash_value=hash_value, queries=[],
            hits=library_hits, model=model,
            latency_ms=int((time.monotonic() - t0) * 1000),
            error="library_elements_match：库内要素重合 ≥3，未调用外部检索",
            floor_status=floor_status, floor_check_id=floor_check_id,
        )

    queries = build_queries(elements, item)
    searcher = searcher or search_candidates
    try:
        sr = await searcher(queries)
    except Exception as e:  # noqa: BLE001
        sr = SearchResult(queries=[], errors=[f"search_failed:{type(e).__name__}"])
    # 单条查询失败不等于「检索不可用」：只要凑够 3 条可用候选就继续判定，
    # 否则任何一个 403/超时都会把整次检查打成 unknown。可用候选不足由判定表兜底。
    usable = sr.usable
    # W289：把「0 次工具调用」也算检索失败。旧口径只看可用候选数，5 条查询根本没
    # 搜、靠剩 1 条凑够 3 个候选时仍判 search_ok=True，等于在空检索上判 passed。
    search_ok = (
        len(usable) >= MIN_USABLE_CANDIDATES
        and len(queries) == QUERY_COUNT
        and sr.no_tool_calls == 0
    )
    # 送判路由 +（W292）正文补强：标题命中或排名前 2 的候选抓 2000 字正文，
    # 其余用 ≤300 字摘要；两次判定仍按原口径校验逐字 quote。
    outcome = await _run_judge(
        elements, usable, llm=llm, model=model,
        fetch_fulltext=fetch_fulltext, fetcher=fetcher,
    )
    judge_ok = outcome.judge_ok
    inconsistent = outcome.inconsistent
    verified = outcome.verified
    judge_err = outcome.error
    status, risk, score = decide_status(
        verified, judge_ok=judge_ok, candidate_count=len(usable),
        search_ok=search_ok, inconsistent=inconsistent,
    )
    # W336：同名硬信号在判定表之外单独生效——LLM 只比「我们自己写的要素」，同名
    # 作品它根本不看（item23「剑骨焚天」就这样 passed）。命中即 review：既不允许
    # passed，又保留「force + override_reason」的人工放行（见常量注释）。
    # unknown 不因撞名改成 review：unknown 本身已 fail-closed，要保住重查通道。
    title_rows = title_collisions(mine, usable)
    title_note = ""
    if title_rows and status in ("passed", "review"):
        status, risk, score = (TITLE_COLLISION_STATUS, TITLE_COLLISION_RISK,
                               TITLE_COLLISION_SCORE)
        title_note = title_collision_note(title_rows)
    # W288：unknown 必须能看出原因（此前候选不足时 error 为空，界面/日志无从判断）。
    unknown_note = (
        _unknown_reason(len(usable), sr.queries, planned=len(queries),
                        no_tool_calls=sr.no_tool_calls)
        if status == "unknown" else ""
    )
    hits = [c.to_public() for c in usable]
    if title_rows:
        mark_title_collisions(hits, title_rows)
    for row in verified:
        for hit in hits:
            if hit["url"] == row["url"]:
                hit.update({
                    "matched_elements": row["matched_elements"],
                    "evidence": row["evidence"],
                    "evidence_source": row.get("evidence_source", EVIDENCE_SNIPPET),
                    "risk": row["risk"], "reason": row["reason"],
                })
                break
    return await _persist_check(
        s, item, gate_scope=gate_scope, status=status, risk=risk, score=score,
        elements=elements, hash_value=hash_value, queries=sr.queries, hits=hits,
        model=model, latency_ms=int((time.monotonic() - t0) * 1000),
        error="；".join(
            ([title_note] if title_note else [])
            + ([unknown_note] if unknown_note else [])
            + sr.errors + ([judge_err] if judge_err else [])
            + ([_fetch_note(outcome.fetch_stats)] if outcome.fetch_stats else [])
        )[:1000],
        floor_status=floor_status, floor_check_id=floor_check_id,
    )


async def gate_item(
    s, item: Any, *, gate_scope: str = "item", force: bool = False,
    allow_review: bool = False, override_reason: str = "",
    llm: Any | None = None, searcher: Callable[..., Any] | None = None,
    model: str = "",
):
    """item → project 前置闸门：重复/blocked/unknown 一律抛错；review 默认也抛。

    W258 分级语义：
    - blocked（高）→ 永远拒绝，`allow_review` 不能越过；
    - review → 默认拒绝；仅当调用方显式 `allow_review=True` 且给了非空
      `override_reason`（≤200 字，由 API 层校验）才放行，并返回 check 供调用方留痕；
    - unknown → 永远拒绝（检查没完成不等于通过）。

    W272（P0 事故修复）：
    - 人工证据（is_manual_check）是**下限**：人工 blocked/high 直接 409，
      **不重跑实时检查、不写新证据**，force 也不能越过；
    - 自动重检只能把风险升上去，不能把人工/既有结论降下来（降级只写追溯行）；
    - force 判定在「最终有效状态」上：有效状态不是 review 时 force 一律无效。
    """
    if getattr(item, "duplicate_of_id", None):
        raise OriginalityGateError(
            int(item.id), "blocked", code="ITEM_DUPLICATE",
            message=f"该灵感是重复条目，请使用 canonical 条目 {item.duplicate_of_id}",
        )
    manual = await latest_manual_check(s, int(item.id))
    if manual is not None and status_severity(manual.status) >= STATUS_SEVERITY["blocked"]:
        # 人工 high：人工结论优先于机器，一次实时重检都不能改变它
        await restore_manual_verdict(s, item, manual)
        raise OriginalityGateError(
            int(item.id), str(manual.status),
            risk=str(getattr(manual, "risk_level", "") or "high"),
            check_id=int(getattr(manual, "id", 0) or 0) or None,
            message="人工已判定原创风险高：人工结论优先，自动重检不能降级，force 无效",
        )
    check = await check_item_originality(
        s, item, gate_scope=gate_scope, force=force, llm=llm,
        searcher=searcher, model=model,
        floor_status=str(manual.status) if manual is not None else "",
        floor_check_id=int(manual.id) if manual is not None else None,
    )
    status = str(getattr(check, "status", "") or "")
    if status == "review" and allow_review and str(override_reason or "").strip():
        # W258：人工确认后的显式放行（调用方负责把决定写进项目并记日志）
        return check
    if status in ("blocked", "review", "unknown"):
        raise OriginalityGateError(
            int(item.id), status, risk=str(getattr(check, "risk_level", "") or ""),
            check_id=int(getattr(check, "id", 0) or 0) or None,
        )
    return check


async def ensure_project_originality(s, drama_id: str, action: str = "") -> Any:
    """项目级付费入口守卫：originality_risk=high 一律拒绝；不存在的项目返回 None。"""
    from ...db.models import DramaProject
    project = await s.get(DramaProject, str(drama_id))
    if project is None:
        return None
    if str(getattr(project, "originality_risk", "") or "").lower() == "high":
        raise ProjectOriginalityHigh(
            drama_id, action=action,
            check_id=getattr(project, "originality_check_id", None),
        )
    return project
