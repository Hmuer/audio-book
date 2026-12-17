"""W302：需求地图统计接口（只读）。

契约：``GET /api/demand-map?days=7``，登录态；形状与前端共同冻结，
实现口径见 ``backend/app/services/demand_map.py`` 顶部注释与 README。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from ..db.models import User
from ..db.session import get_session_factory
from ..services.demand_map import build_demand_map
from .routes import get_current_user

router = APIRouter(
    prefix="/api",
    tags=["demand-map"],
    dependencies=[Depends(get_current_user)],
)


@router.get("/demand-map")
async def demand_map(
    days: int = Query(7, ge=1, le=30),
    user: User = Depends(get_current_user),
):
    factory = get_session_factory()
    async with factory() as session:
        return await build_demand_map(session, days=days)
