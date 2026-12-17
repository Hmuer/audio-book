"""W315：消费式授权留痕（append-only）。

设计（产品定稿）：
- 四类动作必须显式给 `reason_code` + 非空 `reason`（≤200 字），否则 422 且**不执行任何动作**；
- 理由禁纯空格/纯数字，命中敏感词（凭据/密钥/价格）拒绝；
- actor 从 `get_current_user` 派生，**禁止读请求体**；系统任务 `actor_kind=system` + 固定 reason_code；
- `scope_ids` 不建外键：项目/集/镜删除后证据仍保留；
- 与被授权动作**同一事务**写入；`authorization_id` 再落到 `drama_generation_task.progress_json`；
- 只提供 INSERT（append-only）：没有 UPDATE/DELETE 路径；理由不进日志正文、不进 sidecar。
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Iterable

from ...db.models import DramaAuthorization

ACTIONS = ("unblock_project", "cost_override", "regenerate_paid", "reset_breaker")
#: 系统任务固定 reason_code（禁止占位用户）
SYSTEM_REASON_CODES = {
    "regenerate_paid": "system_auto_retry",
    "reset_breaker": "system_breaker_reset",
    "cost_override": "system_cost_override",
    "unblock_project": "system_unblock",
}

REASON_MAX = 200
_DIGITS_ONLY = re.compile(r"^[0-9]+$")
_SENSITIVE = re.compile(r"凭据|密钥|价格|secret|token|password|credential|api[_-]?key", re.I)


class AuthorizationInvalid(ValueError):
    """授权理由不合法（API 映射 422，不执行动作）。"""

    code = "AUTHORIZATION_INVALID"

    def __init__(self, message: str, *, code: str = "AUTHORIZATION_INVALID") -> None:
        self.code = code
        super().__init__(message)


def normalize_reason(reason: str) -> str:
    """校验并返回规范化理由；不合法抛 AuthorizationInvalid（422，不落库）。"""
    text = str(reason or "").strip()
    if not text:
        raise AuthorizationInvalid("必须填写授权理由（reason 不能为空）",
                                   code="AUTHORIZATION_REASON_REQUIRED")
    if len(text) > REASON_MAX:
        raise AuthorizationInvalid(f"授权理由过长（{len(text)} 字，上限 {REASON_MAX} 字）",
                                   code="AUTHORIZATION_REASON_TOO_LONG")
    if not re.search(r"[^\d\s]", text) or _DIGITS_ONLY.match(text.replace(" ", "")):
        raise AuthorizationInvalid("授权理由不能是纯数字", code="AUTHORIZATION_REASON_INVALID")
    if _SENSITIVE.search(text):
        raise AuthorizationInvalid("授权理由不得包含凭据/密钥/价格等敏感信息",
                                   code="AUTHORIZATION_REASON_SENSITIVE")
    return text


def normalize_reason_code(code: str) -> str:
    text = str(code or "").strip().lower()
    if not text:
        raise AuthorizationInvalid("必须提供 reason_code", code="AUTHORIZATION_CODE_REQUIRED")
    if len(text) > 64 or not re.match(r"^[a-z0-9_.:-]+$", text):
        raise AuthorizationInvalid("reason_code 非法（≤64，a-z0-9_.:-）",
                                   code="AUTHORIZATION_CODE_INVALID")
    return text


def _evidence_hash(*, action: str, reason_code: str, actor_kind: str,
                   actor_user_id: int | None, scope_kind: str,
                   scope_ids: Iterable[Any]) -> str:
    payload = json.dumps(
        {"action": action, "reason_code": reason_code, "actor_kind": actor_kind,
         "actor_user_id": actor_user_id, "scope_kind": scope_kind,
         "scope_ids": [str(x) for x in scope_ids]},
        ensure_ascii=False, sort_keys=True,
    )
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def build_authorization_row(
    *, action: str, reason_code: str, reason: str,
    actor_user_id: int | None, scope_kind: str, scope_ids: Iterable[Any],
) -> DramaAuthorization:
    """构造一行授权（调用方在自己的事务里 `s.add(row)` + `flush()`，与动作同事务）。"""
    action = str(action or "").strip()
    if action not in ACTIONS:
        raise AuthorizationInvalid(f"未知授权动作：{action}", code="AUTHORIZATION_ACTION_INVALID")
    code = normalize_reason_code(reason_code)
    text = normalize_reason(reason)
    ids = [str(x) for x in (scope_ids or []) if str(x).strip()]
    actor_kind = "system" if actor_user_id is None else "user"
    if actor_kind == "system":
        # 系统任务固定 reason_code（必须是 system_* 固定值），禁止占位用户
        if not code.startswith("system_"):
            code = SYSTEM_REASON_CODES.get(action) or "system_auto_retry"
    return DramaAuthorization(
        action=action, reason_code=code, reason=text,
        actor_user_id=actor_user_id, actor_kind=actor_kind,
        scope_kind=str(scope_kind or "project")[:16],
        scope_ids_json=json.dumps(ids, ensure_ascii=False),
        evidence_hash=_evidence_hash(
            action=action, reason_code=code, actor_kind=actor_kind,
            actor_user_id=actor_user_id, scope_kind=scope_kind, scope_ids=ids,
        ),
    )


async def authorize_user(
    s, *, action: str, reason_code: str, reason: str, actor_user_id: int | None,
    scope_kind: str, scope_ids: Iterable[Any],
) -> DramaAuthorization:
    """人工授权：同一 session 内 add+flush（与动作同事务；调用方负责 commit）。"""
    if actor_user_id is None:
        raise AuthorizationInvalid("人工授权缺少操作者（禁止匿名放行）",
                                   code="AUTHORIZATION_ACTOR_REQUIRED")
    row = build_authorization_row(
        action=action, reason_code=reason_code, reason=reason,
        actor_user_id=actor_user_id, scope_kind=scope_kind, scope_ids=scope_ids,
    )
    s.add(row)
    await s.flush()
    return row


async def authorize_system(
    s, *, action: str, scope_kind: str, scope_ids: Iterable[Any],
    reason_code: str | None = None, reason: str = "",
) -> DramaAuthorization:
    """系统任务授权：actor_kind=system + 固定 reason_code；理由固定模板，禁止占位用户。"""
    code = reason_code or SYSTEM_REASON_CODES.get(str(action))
    text = reason or f"系统自动执行 {action}（免人工）"
    row = build_authorization_row(
        action=action, reason_code=code or "system", reason=text,
        actor_user_id=None, scope_kind=scope_kind, scope_ids=scope_ids,
    )
    s.add(row)
    await s.flush()
    return row