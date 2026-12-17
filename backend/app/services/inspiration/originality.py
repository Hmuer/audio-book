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

import httpx
from pydantic import BaseModel, Field
from sqlalchemy import select

from ...ai.factory import get_llm
from .collect import (
    EXCERPT_LIMIT,
    SourceFetchError,
    _call_web_search,
    _enrich_urls,
    _resolve_search_llm,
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
EXCERPT_CHARS = 300
QUERY_CONCURRENCY = 3
SEARCH_TIMEOUT_SECONDS = 90.0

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

    @property
    def usable(self) -> list[Candidate]:
        return [c for c in self.candidates if c.title.strip() and c.excerpt.strip()]


# ---------------------------------------------------------------------------
# 纯文本/规则
# ---------------------------------------------------------------------------

def normalize_text(text: Any) -> str:
    return _PUNCT_RE.sub("", str(text or "")).lower()


def normalize_title(title: Any) -> str:
    return normalize_text(title)


def text_similarity(a: Any, b: Any) -> float:
    na, nb = normalize_text(a), normalize_text(b)
    if not na or not nb:
        return 0.0
    return difflib.SequenceMatcher(None, na, nb).ratio()


def title_similarity(a: Any, b: Any) -> float:
    return text_similarity(normalize_title(a), normalize_title(b))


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
    """确定性抽取（零 LLM）：protagonist_json 四要素 + 题材 + 标题核心。"""
    p = _json_load(_item_get(item, "protagonist_json", "{}"))
    title = str(_item_get(item, "title", "") or "")
    genre_major = str(_item_get(item, "genre_major", "") or "")
    genre_minor = str(_item_get(item, "genre_minor", "") or "")
    identity = str(p.get("identity") or "")
    desire = str(p.get("desire") or "")
    obstacle = str(p.get("obstacle") or "")
    finger = str(p.get("golden_finger") or "")
    # E3/E4 只认主角设定里的实字段，不拿 logline/theme 兜底：否则任何同题材同文案
    # 的两条都会凑出 3 个「要素」，库内直接判重误杀。
    core_conflict = obstacle
    unique = "；".join(x for x in (identity, finger, genre_minor) if x)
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

def build_queries(elements: OriginalityElements, item: Any) -> list[dict[str, str]]:
    """6 条固定层查询；只含要素文本，不含原始标题整句（避免直接搜到同名 IP）。"""
    ident = elements.protagonist_identity.strip()
    conflict = elements.core_conflict.strip()
    rule = elements.world_rule.strip()
    prop = elements.key_prop.strip()
    unique = elements.unique_combination.strip()
    core = elements.title_core.strip()
    genre = str(_item_get(item, "genre_major", "") or "")
    era = elements.era.strip()
    short = (core[:12] if core else ident[:12]) or "故事"
    qs: list[str] = [
        f"{genre} 小说 {ident[:24]} {conflict[:24]}".strip(),
        f"{short} 类似 作品 {genre}".strip(),
        f"{ident[:24]} {rule[:28]} 小说".strip(),
        f"{prop[:24]} {unique[:28]} 设定".strip(),
        f"{era[:12]} {genre} {conflict[:28]} 故事".strip(),
        f"{short} {prop[:20]} 相似 题材".strip(),
    ]
    layers = ["L1", "L1", "L2", "L2", "L3", "L3"]
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for layer, q in zip(layers, qs):
        q = _WS_RE.sub(" ", q).strip()
        if not q:
            continue
        if q in seen:
            continue
        seen.add(q)
        out.append({"layer": layer, "query": q})
    # 不足 6 条时用要素短句补齐，仍保证不重复
    filler = [ident, conflict, rule, prop, unique, genre, era, short]
    for text in filler:
        text = _WS_RE.sub(" ", str(text or "")).strip()
        if len(out) >= QUERY_COUNT:
            break
        q = f"{text[:28]} 作品 设定"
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


def platform_of(url: str) -> str:
    host = (url or "").split("//", 1)[-1].split("/", 1)[0].lower()
    for key, label in _PLATFORM_MAP.items():
        if key in host:
            return label
    return host or "未知平台"


async def search_candidates(
    queries: list[dict[str, str]], *,
    timeout: float = SEARCH_TIMEOUT_SECONDS,
    client: httpx.AsyncClient | None = None,
) -> SearchResult:
    """6 查询 → URL → 标题/≤300 字简介；单查询失败记 error，不中断其余。"""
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
            try:
                payload = await _call_web_search(client, search, q["query"], timeout=timeout)
                from .collect import extract_search_urls
                urls = extract_search_urls(payload)[:QUERY_TOP_N]
                result.queries.append({
                    "layer": q["layer"], "query": q["query"], "ok": True,
                    "result_count": len(urls),
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                })
                return urls
            except Exception as e:  # noqa: BLE001
                msg = f"{q['layer']}:{type(e).__name__}:{str(e)[:80]}"
                result.errors.append(msg)
                result.queries.append({
                    "layer": q["layer"], "query": q["query"], "ok": False,
                    "result_count": 0,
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
            if slot < len(urls) and urls[slot] not in seen:
                seen.add(urls[slot])
                merged.append(urls[slot])
    merged = merged[:CANDIDATE_LIMIT]
    if not merged:
        return result
    # 补抓标题/简介（复用采集层的并发+预算，单 URL 失败回退空）
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as c2:
        enriched = await _enrich_urls(c2, merged)
    fetched = datetime.now(UTC).replace(tzinfo=None)
    for url, title, desc in enriched:
        if not title and not desc:
            continue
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
        out = await llm.chat_structured(
            prompt, OriginalityElements, system_prompt=EXTRACT_SYSTEM,
            temperature=0, max_tokens=1200, **extra,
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


def _judge_prompt(elements: OriginalityElements, candidates: list[Candidate]) -> str:
    payload = {
        "elements": _element_pairs(elements),
        "candidates": [
            {"url": c.url, "title": c.title, "platform": c.platform,
             "excerpt": c.excerpt[:EXCERPT_CHARS]}
            for c in candidates
        ],
    }
    return (
        "判断下列候选是否与给定作品共享实质性要素。每个候选输出：url、title、"
        "matched_elements（仅 E1/E3/E4/E5/E6）、evidence（element+quote，quote 必须逐字"
        "来自候选简介）、risk（high/medium/low）、reason。没有实质重合就返回低风险。\n\n"
        + json.dumps(payload, ensure_ascii=False)
    )


async def _judge_once(elements: OriginalityElements, candidates: list[Candidate],
                      llm: Any, model: str = "") -> JudgeResult:
    extra = {"model": model} if model else {}
    out = await llm.chat_structured(
        _judge_prompt(elements, candidates), JudgeResult,
        system_prompt=JUDGE_SYSTEM, temperature=0, max_tokens=2000, **extra,
    )
    return out if isinstance(out, JudgeResult) else JudgeResult(**dict(out))


def _norm_quote(text: Any) -> str:
    return _WS_RE.sub("", str(text or "")).lower()


def verify_verdicts(result: JudgeResult, candidates: list[Candidate]) -> list[dict[str, Any]]:
    """逐字校验：quote 不在候选摘录 -> 该要素不计；未知要素 code 丢弃。"""
    by_url = {c.url: c for c in candidates}
    verified: list[dict[str, Any]] = []
    for hit in result.candidates:
        cand = by_url.get(hit.url) or next(
            (c for c in candidates if c.title and c.title == hit.title), None
        )
        if cand is None:
            continue
        valid: list[str] = []
        quotes: list[dict[str, str]] = []
        for ev in hit.evidence:
            code = str(ev.element or "").strip().upper()
            quote = str(ev.quote or "").strip()
            if code not in ELEMENT_CODES or not quote or len(quote) < 4:
                continue
            if _norm_quote(quote) not in _norm_quote(cand.excerpt):
                continue
            if code not in valid:
                valid.append(code)
            quotes.append({"element": code, "quote": quote[:160]})
        verified.append({
            "url": cand.url, "title": cand.title, "platform": cand.platform,
            "matched_elements": valid, "evidence": quotes,
            "risk": str(hit.risk or "").lower(), "reason": str(hit.reason or "")[:200],
        })
    return verified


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


async def check_item_originality(
    s, item: Any, *, gate_scope: str = "item", force: bool = False,
    llm: Any | None = None, searcher: Callable[..., Any] | None = None,
    model: str = "", now: datetime | None = None,
    floor_status: str = "", floor_check_id: int | None = None,
):
    """跑一次原创闸门：复用 -> 库内 -> 外部检索 -> LLM 判定 -> 证据落库。

    W272 `floor_status`：本次结论不得低于该状态（人工结论 / 同要素既有结论），
    低于时只写 is_current=0 的追溯证据，有效状态与返回的 check 保持下限那条。
    """
    t0 = time.monotonic()
    elements, extract_err = await extract_elements(item, llm=llm, model=model)
    hash_value = elements_hash(elements)
    # W283：不论 force，有效期内同要素/同模板的结论一律复用，不再发外部检索。
    # 生成后自动检查（gate_scope=auto）已把「生成时一次」的结论落库，建项目时直接
    # 复用它，避免同一条目一天内被查两次。`force` 只保留 API 兼容语义（原来它顺带
    # 表示「强制重查」，该行为随本单收掉；结论过期/要素变化/换模板仍会重跑）。
    current = await latest_check(s, int(item.id))
    if check_reusable(current, hash_value, now=now):
        # W272：复用也不能复用出「比人工结论更弱」的状态
        if not floor_status or status_severity(current.status) >= status_severity(
            floor_status
        ):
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
    search_ok = len(usable) >= MIN_USABLE_CANDIDATES and len(queries) == QUERY_COUNT
    # 只把「≥2 要素词面重合」或标题 ≥0.85 的候选交给 LLM
    wants: list[Candidate] = []
    for cand in usable:
        if _candidate_overlap(elements, cand) >= REVIEW_ELEMENT_COUNT:
            wants.append(cand)
        elif title_similarity(elements.title_core, cand.title) >= TITLE_RATIO:
            wants.append(cand)
    judge_ok = True
    inconsistent = False
    verified: list[dict[str, Any]] = []
    judge_err = ""
    if wants:
        if llm is None:
            try:
                llm = get_llm()
            except Exception as e:  # noqa: BLE001
                llm = None
                judge_err = f"no_llm:{type(e).__name__}"
        if llm is None:
            judge_ok = False
        else:
            try:
                first = await _judge_once(elements, wants, llm, model)
                second = await _judge_once(elements, wants, llm, model)
                v1 = verify_verdicts(first, wants)
                v2 = verify_verdicts(second, wants)
                if _verdict_signature(v1) != _verdict_signature(v2):
                    # W250：两次不一致不直接判死，降 review（人工确认）
                    inconsistent = True
                    judge_err = "judge_inconsistent"
                verified = v1
            except Exception as e:  # noqa: BLE001
                judge_ok = False
                judge_err = f"judge_failed:{type(e).__name__}"
    status, risk, score = decide_status(
        verified, judge_ok=judge_ok, candidate_count=len(usable),
        search_ok=search_ok, inconsistent=inconsistent,
    )
    hits = [c.to_public() for c in usable]
    for row in verified:
        for hit in hits:
            if hit["url"] == row["url"]:
                hit.update({
                    "matched_elements": row["matched_elements"],
                    "evidence": row["evidence"],
                    "risk": row["risk"], "reason": row["reason"],
                })
                break
    return await _persist_check(
        s, item, gate_scope=gate_scope, status=status, risk=risk, score=score,
        elements=elements, hash_value=hash_value, queries=sr.queries, hits=hits,
        model=model, latency_ms=int((time.monotonic() - t0) * 1000),
        error="；".join(sr.errors + ([judge_err] if judge_err else []))[:1000],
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
