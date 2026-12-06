"""漫剧草稿项目 REST 路由（§7.13 最小契约，供灵感一键创建）。"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..db.models import DramaProject, User
from ..db.session import get_session_factory
from ..services.drama import create_drama_project, drama_public
from ..services.ownership import is_admin_user
from .routes import get_current_user

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/drama", tags=["drama"], dependencies=[Depends(get_current_user)]
)


class CreateDramaReq(BaseModel):
    title: str = Field(..., min_length=1, max_length=256)
    logline: str = Field(default="", max_length=512)
    audience: str | None = Field(default=None, max_length=32)
    genre_major: str | None = Field(default=None, max_length=64)
    genre_minor: str | None = Field(default=None, max_length=64)
    theme: str | None = Field(default=None, max_length=8000)
    hook: str | None = Field(default=None, max_length=1024)
    protagonist_json: str = Field(default="{}", max_length=8000)
    style: str = Field(default="2D国漫厚涂", max_length=128)
    episodes_target: int = Field(default=10, ge=1, le=1000)
    duration_target_sec: int = Field(default=90, ge=10, le=3600)
    aspect_ratio: str = Field(default="9:16", max_length=16)
    source_inspiration_id: int | None = Field(default=None)


async def _get_checked(session, drama_id: str, user: User) -> DramaProject:
    project = await session.get(DramaProject, drama_id)
    if project is None:
        raise HTTPException(404, "漫剧草稿不存在")
    if is_admin_user(user):
        return project
    if project.owner_user_id == user.id:
        return project
    raise HTTPException(403, "无权访问该漫剧草稿")


@router.post("/projects")
async def api_create_drama_project(
    req: CreateDramaReq, user: User = Depends(get_current_user),
):
    factory = get_session_factory()
    async with factory() as s:
        project, existed = await create_drama_project(
            s,
            owner_user_id=user.id,
            title=req.title,
            logline=req.logline,
            audience=req.audience,
            genre_major=req.genre_major,
            genre_minor=req.genre_minor,
            theme=req.theme,
            hook=req.hook,
            protagonist_json=req.protagonist_json,
            style=req.style,
            episodes_target=req.episodes_target,
            duration_target_sec=req.duration_target_sec,
            aspect_ratio=req.aspect_ratio,
            source_inspiration_id=req.source_inspiration_id,
        )
        await s.commit()
        await s.refresh(project)
        return {**drama_public(project), "idempotent": existed}


@router.get("/projects/{drama_id}")
async def api_get_drama_project(
    drama_id: str, user: User = Depends(get_current_user),
):
    factory = get_session_factory()
    async with factory() as s:
        project = await _get_checked(s, drama_id, user)
        return drama_public(project)
