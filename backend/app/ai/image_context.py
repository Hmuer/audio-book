"""生成上下文（contextvar）：让 provider 在不改接口签名的情况下拿到 drama 项目上下文。

用途：LibTV CLI 通道必须按 audio-book 的 drama 项目映射到具体画布 UUID；
封面等无 drama 的调用不设置上下文，工厂会回退到原 HTTP 图片通道。

`contextvars` 在同一协程/任务内自动传播，不会串项目；不要用全局变量替代。
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator

_CTX: ContextVar[dict] = ContextVar("drama_media_gen_ctx", default={})


@contextmanager
def media_gen_context(**kwargs) -> Iterator[None]:
    token = _CTX.set({**_CTX.get(), **kwargs})
    try:
        yield
    finally:
        _CTX.reset(token)


def current_media_context() -> dict:
    return dict(_CTX.get())


def current_drama_id() -> str | None:
    value = _CTX.get().get("drama_id")
    return str(value) if value else None


def current_request_key() -> str:
    value = _CTX.get().get("request_key")
    return str(value) if value else ""
