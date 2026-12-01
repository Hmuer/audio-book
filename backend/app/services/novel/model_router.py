"""按角色路由模型（P1）。

配置：settings.NOVEL_DEFAULT_ROLE_MODELS 为 JSON 字符串，例如：
  {"concept": "MiniMax-M3", "prose": "MiniMax-M3", "checker": "MiniMax-M3-fast", "default": ""}
空值/未配置 → 返回 None（使用当前激活模型）。
"""
from __future__ import annotations

import json

from ...core.config import settings


def role_model(role: str) -> str | None:
    raw = getattr(settings, "NOVEL_DEFAULT_ROLE_MODELS", "") or ""
    if not raw.strip():
        return None
    try:
        mapping = json.loads(raw)
    except Exception:
        return None
    if not isinstance(mapping, dict):
        return None
    val = mapping.get(role)
    if not val:
        val = mapping.get("default")
    return val if isinstance(val, str) and val.strip() else None
