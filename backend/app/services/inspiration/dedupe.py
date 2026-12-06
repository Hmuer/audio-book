"""去重：URL 精确、标题近似（difflib ≥0.88）、主题（30 天 dedupe_key）。

dedupe_key = sha256(genre_major + ":" + 核心主题词)。核心主题词取提炼后
灵感的 `theme`（核心情绪价值）的规整形式。
"""
from __future__ import annotations

import difflib
import hashlib
import re
from urllib.parse import urlparse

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
    """标题近似比较用的规整：去空白、去常见标点、小写。"""
    text = re.sub(r"[\s\-—_|:：,，.。!！?？\"'“”‘’()（）\[\]【】]+", "", title or "")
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

    核心主题词取 theme 的规整形式（去空白/标点，截断）。
    """
    core = re.sub(r"[\s\-—_|:：,，.。!！?？\"'“”‘’()（）\[\]【】]+", "", theme or "")
    raw = f"{genre_major}:{core}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:64]


def is_topic_duplicate(
    dedupe_key: str, existing_keys: list[str] | set[str],
) -> bool:
    """是否与近 N 天已有灵感的 dedupe_key 撞车。"""
    return dedupe_key in set(existing_keys)
