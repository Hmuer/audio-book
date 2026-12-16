"""W246：项目冻结（停止投入）的统一守卫。

背景：灵感流水线把现成作品当素材，6 个项目全部冻结、不再投入（保留产物作内部技术验证）。
冻结必须是**技术上真的拦得住**：一切会产生费用或新媒体产物的入口都拒绝，且不向上游发起任何调用。

设计：
- 唯一判定 = `drama_projects.frozen_at` 非空（`frozen_reason` 只作展示）；
- 守卫函数 `ensure_project_writable(s, drama_id, action)` 放在**服务层**入口
  （shots/assets/video/tts/compose/pipeline/queue/season_text），队列/脚本直接调用也拦得住；
- 纯文本编辑、内容版本、提示词编辑、查看、统计、导出报告**不调用**守卫，因此不受影响；
- 抛 `ProjectFrozen`，API 层统一映射 409 + `code=PROJECT_FROZEN`（带 `frozen_reason`）。
"""
from __future__ import annotations

from datetime import UTC, datetime

from ...db.models import DramaProject


class ProjectFrozen(RuntimeError):
    """项目已冻结：拒绝一切产生费用/新媒体产物的动作。"""

    code = "PROJECT_FROZEN"
    status = 409

    def __init__(self, drama_id: str, *, reason: str = "", action: str = "") -> None:
        self.drama_id = str(drama_id)
        self.reason = str(reason or "")
        self.action = str(action or "")
        message = "项目已冻结，已停止一切生成与导出"
        if self.action:
            message += f"（{self.action}被拒）"
        if self.reason:
            message += f"：{self.reason}"
        super().__init__(message)


def is_frozen(project: DramaProject | None) -> bool:
    return project is not None and getattr(project, "frozen_at", None) is not None


async def ensure_project_writable(s, drama_id: str, action: str = "") -> DramaProject | None:
    """冻结守卫：项目冻结则抛 `ProjectFrozen`；项目不存在返回 None（保持调用方原有 404/错误语义）。

    注意：**读取型/纯文本编辑**入口不要调用本函数（冻结不锁整理）。
    """
    project = await s.get(DramaProject, str(drama_id))
    if project is None:
        return None
    if is_frozen(project):
        raise ProjectFrozen(
            drama_id,
            reason=str(getattr(project, "frozen_reason", "") or ""),
            action=action,
        )
    return project


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def freeze_project(
    s, project: DramaProject, *, reason: str = "", user_id: int | None = None,
) -> DramaProject:
    """冻结（幂等）：已冻结时保留首次的 `frozen_at` 与原因，不刷新时间。"""
    if is_frozen(project):
        return project
    project.frozen_at = _now()
    project.frozen_reason = (str(reason or "").strip()[:512] or None)
    project.updated_at = project.frozen_at
    return project


async def unfreeze_project(
    s, project: DramaProject, *, user_id: int | None = None,
) -> DramaProject:
    """解冻：清空两列（重复解冻幂等）。"""
    if not is_frozen(project) and not getattr(project, "frozen_reason", None):
        return project
    project.frozen_at = None
    project.frozen_reason = None
    project.updated_at = _now()
    return project