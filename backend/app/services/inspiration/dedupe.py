"""去重：URL 精确、标题近似（difflib ≥0.88）、主题（30 天 dedupe_key）。

dedupe_key = sha256(genre_major + ":" + 核心主题词)。核心主题词取提炼后
灵感的 `theme`（核心情绪价值）的规整形式。
"""
from __future__ import annotations

import difflib
import hashlib
import re
from urllib.parse import urlparse

from .hanzi_fold import fold_traditional_cached
from .types import Signal

_WS_RE = re.compile(r"\s+")


def normalize_url(url: str) -> str:
    """URL 规范化：去 utm/跟踪参数、统一小写域名、去 fragment、去尾斜杠。"""
    raw = (url or "").strip()
    if not raw:
        return ""
    # 去 fragment
    raw = raw.split("#", 1)[0]
    try:
        parsed = urlparse(raw)
        scheme = parsed.scheme.lower()
        host = parsed.netloc.lower()
        path = parsed.path.rstrip("/")
        # 去 utm_* 跟踪参数（保留其它 query）
        query = ""
        if parsed.query:
            parts = [p for p in parsed.query.split("&") if not p.lower().startswith("utm_")]
            query = "&".join(parts)
        result = f"{scheme}://{host}{path}"
        if query:
            result += f"?{query}"
        return result
    except ValueError:
        return raw.rstrip("/")


def url_key(url: str) -> str:
    """URL 精确去重 key（规范化后的 sha1）。"""
    return hashlib.sha1(normalize_url(url).encode("utf-8")).hexdigest()


def _norm_title(title: str) -> str:
    """标题近似比较用的规整：占位符先归一为不可比 token（空串），再去空白/标点、小写。

    W398：`{{P1}}…` 这类占位符文本在不同新条目里完全相同，不归一会让跨天去重
    把结构相似的新条目全部误判为重复。
    W423：繁简折叠——台/港站点与起点常同时出现繁体与简体标题（「重生之將門毒後」
    对「重生之将门毒后」SequenceMatcher 只 0.571，低于 0.85/0.88 阈值），折成简体
    后再比，避免同一作品被算成两条。只影响比较键，不写回存储文本。
    """
    from ..naming.placeholders import normalize_for_comparison

    text = re.sub(
        r"[\s\-—_|:：,，.。!！?？\"'“”‘’()（）\[\]【】]+", "",
        fold_traditional_cached(normalize_for_comparison(title or "")),
    )
    return text.lower()


def dedupe_signals(signals: list[Signal]) -> list[Signal]:
    """精确（URL hash）+ 标题近似（SequenceMatcher ≥0.88）去重。"""
    seen_url: set[str] = set()
    kept: list[Signal] = []
    kept_norms: list[str] = []
    for s in signals:
        key = url_key(s.url)
        if key in seen_url:
            continue
        norm = _norm_title(s.title)
        duplicate = False
        if norm:
            for existing in kept_norms:
                if difflib.SequenceMatcher(None, norm, existing).ratio() >= 0.88:
                    duplicate = True
                    break
        if duplicate:
            continue
        seen_url.add(key)
        kept.append(s)
        kept_norms.append(norm)
    return kept


def topic_dedupe_key(genre_major: str, theme: str) -> str:
    """主题去重 key：sha256(genre_major + ":" + 核心主题词)。

    核心主题词取 theme 的规整形式（去空白/标点，繁简折叠，截断）。
    """
    from ..naming.placeholders import normalize_for_comparison

    core = re.sub(
        r"[\s\-—_|:：,，.。!！?？\"'“”‘’()（）\[\]【】]+", "",
        fold_traditional_cached(normalize_for_comparison(theme or "")),
    )
    if not core:
        # 全占位符主题：退回原始规整（仍去掉花括号），避免所有条目都退化成同一空 key
        core = re.sub(
            r"[\s\-—_|:：,，.。!！?？\"'“”‘’()（）\[\]【】{}]+", "", theme or "",
        )
        core = fold_traditional_cached(core)
    raw = f"{genre_major}:{core}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:64]


def is_topic_duplicate(
    dedupe_key: str, existing_keys: list[str] | set[str],
) -> bool:
    """是否与近 N 天已有灵感的 dedupe_key 撞车。"""
    return dedupe_key in set(existing_keys)


# ---------------------------------------------------------------------------
# W248 C5：跨天去重三通道（标题 / logline·theme / 要素重合）
# ---------------------------------------------------------------------------

#: 近 N 天窗口（与「7 天题材配额」对齐）
CROSS_DAY_DAYS = 7
#: 标题近似阈值（沿用库内标题去重口径）
CROSS_TITLE_RATIO = 0.85
#: logline / theme 文本近似阈值（零成本替代 embedding）
CROSS_TEXT_RATIO = 0.65
#:  protagonist_json 要素重合数（四要素里 ≥3 相同才算同一故事）
CROSS_ELEMENT_OVERLAP = 3


def _get(obj, key, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _protagonist_elements(item) -> set[str]:
    """提取主角四要素 + 细分题材（规整后），用于「要素重合 ≥3」通道。"""
    raw = _get(item, "protagonist_json") or {}
    if isinstance(raw, str):
        try:
            import json as _json
            raw = _json.loads(raw)
        except (TypeError, ValueError):
            raw = {}
    elements: set[str] = set()
    if isinstance(raw, dict):
        for key in ("identity", "desire", "obstacle", "golden_finger"):
            text = _norm_title(str(raw.get(key) or ""))
            if len(text) >= 2:
                elements.add(text)
    minor = _norm_title(str(_get(item, "genre_minor") or ""))
    if len(minor) >= 2:
        elements.add(minor)
    return elements


def find_cross_day_duplicate(item, recent_items) -> object | None:
    """在近 N 天已有条目里找最早的一条重复；没有则 None。

    三通道任一命中即算重复：
    1. 标题 SequenceMatcher ≥0.85；
    2. logline 或 theme 的 SequenceMatcher ≥0.65；
    3. 主角四要素 + 细分题材重合 ≥3。

    `item` / `recent_items` 可以是 ORM 对象或 dict（测试用 dict）。
    返回**最早**命中的那条（保留最早、不删条）。
    """
    title = _norm_title(str(_get(item, "title") or ""))
    logline = _norm_title(str(_get(item, "logline") or ""))
    theme = _norm_title(str(_get(item, "theme") or ""))
    elements = _protagonist_elements(item)
    best = None
    for prev in recent_items or []:
        if prev is item:
            continue
        prev_title = _norm_title(str(_get(prev, "title") or ""))
        prev_logline = _norm_title(str(_get(prev, "logline") or ""))
        prev_theme = _norm_title(str(_get(prev, "theme") or ""))
        matched = False
        if title and prev_title and difflib.SequenceMatcher(
            None, title, prev_title
        ).ratio() >= CROSS_TITLE_RATIO:
            matched = True
        if not matched and logline and prev_logline and difflib.SequenceMatcher(
            None, logline, prev_logline
        ).ratio() >= CROSS_TEXT_RATIO:
            matched = True
        if not matched and theme and prev_theme and difflib.SequenceMatcher(
            None, theme, prev_theme
        ).ratio() >= CROSS_TEXT_RATIO:
            matched = True
        if not matched and elements:
            prev_elements = _protagonist_elements(prev)
            if len(elements & prev_elements) >= CROSS_ELEMENT_OVERLAP:
                matched = True
        if matched:
            best = prev  # 调用方按时间升序传入，首个命中即最早
            break
    return best
