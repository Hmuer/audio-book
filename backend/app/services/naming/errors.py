# -*- coding: utf-8 -*-
"""起名内核的统一错误类型（API 层据此映射 HTTP 状态码）。"""

from __future__ import annotations


class NamingError(Exception):
    """起名失败。`code` 是稳定错误码，`detail` 给人看。"""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail or code
        super().__init__(f"{code}: {self.detail}")

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "detail": self.detail}
