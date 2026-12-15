"""漫剧质检/重试路由（P4 · 后端·漫剧 B 的占位文件）。

现只有空 APIRouter：由 B 在 P4 填入候选列表/选中/unblock 等接口。
注册点见 `main.py` 的 `include_router(drama_qa_router)`。
"""
from __future__ import annotations

from fastapi import APIRouter

router = APIRouter(prefix="/api/drama", tags=["drama"])


@router.get("/qa/health")
async def qa_health() -> dict:
    """占位健康检查（P4 之前保持可用，便于前端探测路由已挂载）。"""
    return {"router": "drama_qa", "status": "placeholder"}
