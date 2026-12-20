# -*- coding: utf-8 -*-
"""起名内核（W393 P0）：确定性起名 + 名称台账。

对外的稳定入口（`api/naming_routes.py` 只用这里）：

- `generate(...)` / `kinds_info()` / `available_count(kind)` —— 候选生成（不写库）
- `ledger` 下的读写 —— 台账（写库，供自动流程采用/换名/锁定）
- `NamingError` —— 统一错误类型
"""

from __future__ import annotations

from .core import (
    AVAILABLE_CAP,
    MAX_COUNT,
    MIN_COUNT,
    available_count,
    clear_cache as clear_core_cache,
    generate,
    kinds_info,
    kinds_payload,
    resolve_seed,
)
from .errors import NamingError
from .kinds import (
    KINDS,
    LABELS,
    QUALITY_TIER,
    filters_for,
    normalize_era,
    normalize_gender,
    normalize_kind,
    tier_for,
)
from .ledger import (
    OWNER_TYPES,
    adopt_entry,
    clear_slot,
    list_entries,
    project_name_list,
    serialize,
    set_lock,
    validate_owner,
    validate_slot,
    write_entry,
)

__all__ = [
    "AVAILABLE_CAP",
    "KINDS",
    "LABELS",
    "MAX_COUNT",
    "MIN_COUNT",
    "OWNER_TYPES",
    "NamingError",
    "QUALITY_TIER",
    "adopt_entry",
    "available_count",
    "clear_core_cache",
    "clear_slot",
    "filters_for",
    "generate",
    "kinds_info",
    "kinds_payload",
    "list_entries",
    "normalize_era",
    "normalize_gender",
    "normalize_kind",
    "project_name_list",
    "resolve_seed",
    "serialize",
    "set_lock",
    "tier_for",
    "validate_owner",
    "validate_slot",
    "write_entry",
]
