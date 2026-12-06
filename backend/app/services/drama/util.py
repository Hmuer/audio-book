"""漫剧共享工具：稳定 hash（seed 锚）、路径、JSON 安全读写。"""
from __future__ import annotations

import hashlib
import json


def stable_hash(*parts) -> int:
    """确定性 31-bit seed：hash 任意字段，重生成只增 seed_offset 不改其他镜。"""
    raw = "|".join(str(p) for p in parts)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return int(digest[:8], 16) % 2_000_000_000


def jload(raw: str | None, default=None):
    try:
        return json.loads(raw or "{}")
    except (TypeError, ValueError):
        return default if default is not None else {}


def jdump(value) -> str:
    return json.dumps(value, ensure_ascii=False)
