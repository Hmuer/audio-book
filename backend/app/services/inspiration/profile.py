"""W248 输入端隔离：元数据画像、爽点封闭词表、需求格与标题零泄漏断言。

设计目标（见 W248 A1–A5）：
- 采集期把榜单页上**真实存在**的字段解析进 `Signal.meta_json`（名次/月票/分类/
  字数/作者/query），派生字段（热度分位、上新状态、受众渠道）用**规则**算，不让 LLM 算；
- 标题、简介、链接、作者、封面、人物名**永不进入提示词**。唯一漏斗是
  `to_llm_view()` / `DemandCell.to_view()`，键集合由白名单常量枚举；
- 爽点标签来自封闭词表 `TAG_VOCAB`（≤24），由唯一允许读标题+简介的批分类器产出；
  标签越界/抄书名 → 整批作废（不失败、继续跑）；
- 提炼改喂「题材 × 爽点 × 受众 × 渠道 + 条目数/热度分位/上新速度/来源数」需求格。

本模块保持纯函数，不依赖网络/DB/LLM，便于离线单测。
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

from .constants import AUDIENCE_GENRES, GENRE_MAJORS, NOVEL_GENRES, genre_hint
from .types import InspirationError, Signal

# ---------------------------------------------------------------------------
# 爽点封闭词表（≤24）。只允许这些词进入标签与需求格。
# ---------------------------------------------------------------------------
TAG_VOCAB: tuple[str, ...] = (
    "逆袭", "复仇", "系统", "年代", "规则怪谈", "职场",
    "重生", "穿越", "打脸", "装逼", "无敌", "种田",
    "美食", "日常", "悬疑", "灵异", "宫斗", "宅斗",
    "甜宠", "虐恋", "热血", "升级", "群像", "脑洞",
)

#: 爽点 → 故事引擎（需求格的第二维；同轮每个引擎最多出 1 条）
TAG_TO_ENGINE: dict[str, str] = {
    "系统": "金手指穿越", "穿越": "金手指穿越", "重生": "金手指穿越", "无敌": "金手指穿越",
    "脑洞": "金手指穿越",
    "复仇": "复仇反杀", "打脸": "复仇反杀", "装逼": "复仇反杀",
    "逆袭": "爽感升级", "升级": "爽感升级", "热血": "爽感升级",
    "年代": "年代日常", "种田": "年代日常", "美食": "年代日常", "日常": "年代日常",
    "悬疑": "悬疑规则", "灵异": "悬疑规则", "规则怪谈": "悬疑规则",
    "宫斗": "权谋职场", "宅斗": "权谋职场", "职场": "权谋职场",
    "甜宠": "情感群像", "虐恋": "情感群像", "群像": "情感群像",
}
STORY_ENGINES: tuple[str, ...] = (
    "爽感升级", "复仇反杀", "金手指穿越", "年代日常",
    "悬疑规则", "权谋职场", "情感群像", "其他",
)

#: 起点榜单频道名 → 我们的一级题材（实测导航：catid21 玄幻 / 22 仙侠 / 4 都市 …）
QIDIAN_CATEGORY_TO_GENRE: dict[str, str] = {
    "玄幻": "玄幻", "奇幻": "奇幻", "武侠": "武侠", "仙侠": "仙侠",
    "都市": "都市", "现实": "现实", "军事": "军事", "历史": "历史",
    "游戏": "游戏", "体育": "体育", "科幻": "科幻",
    "悬疑灵异": "悬疑", "悬疑": "悬疑", "灵异": "灵异恐怖",
    "诸天无限": "无限流", "轻小说": "N次元", "二次元": "N次元",
}

#: 受众推导：只出现在女频库的一级题材
_FEMALE_ONLY_GENRES: tuple[str, ...] = (
    "现代言情", "古代言情", "幻想言情", "年代种田", "耽美", "百合",
)

#: 允许进入 LLM 的信号视图键（白名单；多一个键都算违约）
LLM_SIGNAL_KEYS: frozenset[str] = frozenset({
    "rank_pos", "list_size", "votes", "category_path", "word_count",
    "source_kind", "platform", "audience_channel", "heat_percentile",
    "newness", "tags", "query",
})

#: 需求格视图键（同样白名单；不得出现 title/excerpt/url/author）
LLM_CELL_KEYS: frozenset[str] = frozenset({
    "id", "genre_major", "tags", "audience", "audience_channel", "story_engine",
    "count", "source_count", "avg_heat_percentile", "new_ratio", "votes_sum",
    "queries", "newness_mix",
    # W327：格子驱动路径的目标格视图新增键（见 inspiration/cells_target.py
    # TargetCell.to_view()；tests/test_inspiration_isolation.py 断言两者同集）
    "form", "form_label", "genre_l1", "genre_l2", "genre_name",
    "demand_signals", "form_median", "quality_note", "refutation",
    # W456：族冷却后的题材约束（与 cells_target.TARGET_VIEW_EXTRA_KEYS 同步）
    "allowed_genres", "cooled_genres",
})

_PUNCT_RE = re.compile(
    r"[\s\-—_|:：,，.。!！?？\"'“”‘’()（）\[\]【】《》<>/\\]+"
)


def normalize_text(text: str) -> str:
    return _PUNCT_RE.sub("", (text or "")).strip().lower()


# ---------------------------------------------------------------------------
# 元数据派生（确定性规则）
# ---------------------------------------------------------------------------

def audience_of(genre_major: str) -> str:
    """按题材库推导受众；仅女频独有题材判 female，其余 male。"""
    genre = (genre_major or "").strip()
    male_genres = set(AUDIENCE_GENRES.get("male", []))
    female_genres = set(AUDIENCE_GENRES.get("female", []))
    if genre in _FEMALE_ONLY_GENRES and genre not in male_genres:
        return "female"
    if genre in female_genres and genre not in male_genres:
        return "female"
    return "male"


def genre_of_meta(category_path: str, title: str, excerpt: str) -> str:
    """分类优先（榜单真实分类），否则标题/简介关键词，最后落「短篇其他」。"""
    for part in str(category_path or "").replace("/", "·").split("·"):
        part = part.strip()
        if part in QIDIAN_CATEGORY_TO_GENRE:
            return QIDIAN_CATEGORY_TO_GENRE[part]
    hint = genre_hint(" ".join([title or "", excerpt or "", category_path or ""]))
    if hint:
        return hint
    return "短篇其他"


def _parse_metric(raw: str) -> int | None:
    """把「5.67万月票」「76.09万字」「1234」解析成整数；解析不到返回 None。"""
    text = (raw or "").strip()
    m = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*(万|亿)?", text)
    if not m:
        return None
    value = float(m.group(1))
    unit = m.group(2)
    if unit == "万":
        value *= 10000
    elif unit == "亿":
        value *= 100000000
    return int(round(value))


def _word_count_of(raw: str) -> int | None:
    if "字" not in (raw or ""):
        return None
    return _parse_metric(raw)


def newness_of(*, rank_channel: str, word_count: int | None, source_kind: str) -> str:
    """上新状态（规则算，不让 LLM 猜）：

    - 起点新书榜 → new；
    - 起点月票/分类榜按字数：<50 万 new / <150 万 rising / 否则 established；
    - 搜索与短剧榜没有稳定字段 → unknown（不编造）。
    """
    if rank_channel == "newbook":
        return "new"
    if source_kind == "rank" and word_count is not None:
        if word_count < 500_000:
            return "new"
        if word_count < 1_500_000:
            return "rising"
        return "established"
    return "unknown"


def heat_percentile_of(rank_pos: int | None, list_size: int | None) -> float | None:
    """1 - rank/list_size（rank 从 1 起）；缺字段返回 None。"""
    if not rank_pos or not list_size or list_size <= 0:
        return None
    value = 1.0 - float(rank_pos) / float(list_size)
    return round(max(0.0, min(1.0, value)), 3)


def finalize_signal(
    signal: Signal,
    *,
    platform: str = "web",
    source_kind: str = "rank",
    audience_channel: str = "general_web",
    rank_channel: str = "",
    query: str = "",
) -> Signal:
    """补齐派生字段并写回 `meta_json`（原地）。采集器解析完原始字段后调用。"""
    meta = dict(signal.meta_json or {})
    meta.setdefault("platform", platform)
    meta.setdefault("source_kind", source_kind)
    meta.setdefault("audience_channel", audience_channel)
    if query:
        meta.setdefault("query", query)
    rank_pos = meta.get("rank_pos")
    list_size = meta.get("list_size")
    meta["heat_percentile"] = heat_percentile_of(
        int(rank_pos) if rank_pos else None,
        int(list_size) if list_size else None,
    )
    word_count = meta.get("word_count")
    meta["newness"] = newness_of(
        rank_channel=rank_channel,
        word_count=int(word_count) if word_count else None,
        source_kind=str(meta.get("source_kind") or source_kind),
    )
    meta["genre_major"] = genre_of_meta(
        str(meta.get("category_path") or ""), signal.title, signal.excerpt,
    )
    meta["tags"] = list(meta.get("tags") or [])
    signal.meta_json = meta
    return signal


def to_llm_view(signal: Signal) -> dict[str, Any]:
    """唯一漏斗：把信号收敛成白名单字段。

    **绝不包含** title / excerpt / url / 作者 / 封面 / 人物名；键集合必须 ⊆
    `LLM_SIGNAL_KEYS`（测试断言）。
    """
    meta = signal.meta_json or {}
    view: dict[str, Any] = {
        "rank_pos": meta.get("rank_pos"),
        "list_size": meta.get("list_size"),
        "votes": meta.get("votes"),
        "category_path": meta.get("category_path") or "",
        "word_count": meta.get("word_count"),
        "source_kind": meta.get("source_kind") or signal.source_type,
        "platform": meta.get("platform") or "web",
        "audience_channel": meta.get("audience_channel") or "general_web",
        "heat_percentile": meta.get("heat_percentile"),
        "newness": meta.get("newness") or "unknown",
        "tags": list(meta.get("tags") or []),
        "query": meta.get("query") or "",
    }
    return {k: v for k, v in view.items() if k in LLM_SIGNAL_KEYS}


# ---------------------------------------------------------------------------
# 需求格（DemandCell）
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class DemandCell:
    """题材 × 爽点（主标签）× 受众 × 渠道 的需求格。"""

    cell_id: str
    genre_major: str
    tag: str
    audience: str
    audience_channel: str
    story_engine: str
    signals: list[Signal] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.signals)

    @property
    def source_count(self) -> int:
        return len({s.source_id for s in self.signals if s.source_id is not None})

    @property
    def avg_heat_percentile(self) -> float:
        vals = [
            float(s.meta_json.get("heat_percentile"))
            for s in self.signals
            if (s.meta_json or {}).get("heat_percentile") is not None
        ]
        return round(sum(vals) / len(vals), 3) if vals else 0.0

    @property
    def new_ratio(self) -> float:
        if not self.signals:
            return 0.0
        new = sum(1 for s in self.signals if (s.meta_json or {}).get("newness") == "new")
        return round(new / len(self.signals), 3)

    @property
    def votes_sum(self) -> int:
        return sum(int((s.meta_json or {}).get("votes") or 0) for s in self.signals)

    @property
    def queries(self) -> list[str]:
        seen: list[str] = []
        for s in self.signals:
            q = str((s.meta_json or {}).get("query") or "").strip()
            if q and q not in seen:
                seen.append(q)
        return seen

    @property
    def newness_mix(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for s in self.signals:
            key = str((s.meta_json or {}).get("newness") or "unknown")
            out[key] = out.get(key, 0) + 1
        return out

    def to_view(self) -> dict[str, Any]:
        """需求画像视图（白名单键；不得含标题/摘录/链接）。"""
        return {
            "id": self.cell_id,
            "genre_major": self.genre_major,
            "tags": [self.tag] if self.tag else [],
            "audience": self.audience,
            "audience_channel": self.audience_channel,
            "story_engine": self.story_engine,
            "count": self.count,
            "source_count": self.source_count,
            "avg_heat_percentile": self.avg_heat_percentile,
            "new_ratio": self.new_ratio,
            "votes_sum": self.votes_sum,
            "queries": self.queries,
            "newness_mix": self.newness_mix,
        }


def cell_id_of(genre_major: str, tag: str, audience: str, channel: str) -> str:
    raw = f"{genre_major}|{tag}|{audience}|{channel}"
    return "c_" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]


def build_cells(signals: Iterable[Signal]) -> list[DemandCell]:
    """按「一条信号只进其主标签格子」聚合，避免一对多把格子打碎。

    - 主标签取 meta.tags[0]（标签分类器按顺序输出，第一个视为主要爽点）；
    - 无标签进 tag="" 格（引擎「其他」）；
    - 无题材/非法题材已在 finalize 兜底成合法一级题材。
    """
    cells: dict[str, DemandCell] = {}
    for sig in signals:
        meta = sig.meta_json or {}
        tags = [t for t in (meta.get("tags") or []) if t in TAG_VOCAB]
        tag = tags[0] if tags else ""
        genre = str(meta.get("genre_major") or "").strip()
        if genre not in NOVEL_GENRES:
            genre = genre_hint(sig.title + " " + sig.excerpt) or "短篇其他"
        audience = audience_of(genre)
        channel = str(meta.get("audience_channel") or "general_web")
        engine = TAG_TO_ENGINE.get(tag, "其他")
        cid = cell_id_of(genre, tag, audience, channel)
        cell = cells.get(cid)
        if cell is None:
            cell = DemandCell(
                cell_id=cid, genre_major=genre, tag=tag, audience=audience,
                audience_channel=channel, story_engine=engine,
            )
            cells[cid] = cell
        cell.signals.append(sig)
    return list(cells.values())


# ---------------------------------------------------------------------------
# 标题零泄漏扫描（组装层断言）
# ---------------------------------------------------------------------------

def title_fragments(title: str, min_len: int = 4) -> set[str]:
    """标题规整后的整体 + ≥min_len 字连续片段。"""
    norm = normalize_text(title)
    if len(norm) < min_len:
        return set()
    frags = {norm}
    for i in range(0, len(norm) - min_len + 1):
        frags.add(norm[i:i + min_len])
    return frags


def find_title_leaks(
    prompt: str, titles: Iterable[str], *, baseline_prompt: str = "",
) -> list[str]:
    """返回泄漏命中（标题/片段）；baseline 里本来就有的片段（静态模板/题材库）不算。

    只比对规整后的文本：真实 prompt 里不可能出现原文标点组合，规整后比对更稳。
    """
    haystack = normalize_text(prompt)
    baseline = normalize_text(baseline_prompt)
    hits: list[str] = []
    for title in titles:
        for frag in title_fragments(title):
            if frag and frag in haystack and frag not in baseline:
                hits.append(frag)
    return sorted(set(hits))


def assert_no_title_leak(
    prompt: str, titles: Iterable[str], *, baseline_prompt: str = "",
) -> None:
    """标题零泄漏断言：命中即 fail（W248 A5）。"""
    hits = find_title_leaks(prompt, titles, baseline_prompt=baseline_prompt)
    if hits:
        raise InspirationError(
            "提炼提示词泄漏了标题/书名片段（输入端隔离失败）："
            + "、".join(hits[:5])
        )


# ---------------------------------------------------------------------------
# 标签校验（越界整批作废）
# ---------------------------------------------------------------------------

def validate_tag_batch(
    batch: list[Signal], tags_by_sid: dict[str, list[str]],
) -> dict[str, list[str]]:
    """校验批分类器输出。

    - 标签必须 ⊆ TAG_VOCAB，单项 ≤3 个；
    - 标签不得等于本批任何书名/作者名（规整后整串相等即视为抄标题）；
    - 任何一项越界 → **整批作废**（返回 {}，本轮继续跑，标签为空）。
    """
    titles = {normalize_text(s.title) for s in batch if normalize_text(s.title)}
    authors = {
        normalize_text(str((s.meta_json or {}).get("author") or ""))
        for s in batch
    } - {""}
    clean: dict[str, list[str]] = {}
    for sid, tags in tags_by_sid.items():
        if not isinstance(tags, list):
            return {}
        if len(tags) > 3:
            return {}
        for tag in tags:
            text = str(tag or "").strip()
            if not text:
                continue
            if text not in TAG_VOCAB:
                return {}
            norm = normalize_text(text)
            if norm in titles or norm in authors:
                return {}
            clean.setdefault(sid, []).append(text)
    return clean
