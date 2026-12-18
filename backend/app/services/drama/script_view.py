"""W346：可读剧本投影（只读，不改表结构）。

背景（W343 诊断）：`episode_script` 内容版本只有「集纲对象 + 1–2 段叙事」，
台词在 `drama_shots.lines_json`，编辑器看不到任何对白——用户按「剧本」读到的
其实是集纲摘要。本模块把 **分场正文 + 逐镜台词 + 镜头时长** 按场合并成一份
人读文本，随 `GET /api/drama/content/episode_script/{id}` 以只读字段 `script_text`
返回（不写库、不进版本、不影响保存语义）。

输出形状（示例）：

    第1集 雨夜折卡

    【场 1-1｜夜】
    雨夜，林晚在收银台内侧值夜班，陈姐收拾东西准备走……
    镜1（30 秒）
      陈姐：晚晚，我先走了啊，店里没事，没事。
      林晚：陈姐，你心里可不是这么说的。
"""
from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select

from ...db.models import DramaAsset, DramaEpisode, DramaShot
from . import scenes as scenes_mod


def _name_map(assets: list[DramaAsset]) -> dict[int, str]:
    return {int(a.id): str(a.name or f"资产{a.id}") for a in assets}


def _lines_of(raw: Any) -> list[dict]:
    if isinstance(raw, list):
        data = raw
    else:
        try:
            data = json.loads(str(raw or "[]"))
        except (TypeError, ValueError):
            data = []
    return [x for x in data if isinstance(x, dict)]


def render_script_text(
    *, title: str, idx: int, scenes: list[dict], shots: list[dict],
    names: dict[int, str],
) -> str:
    """纯函数：把分场 + 分镜合成可读文本（便于单测，不碰 DB）。"""
    by_scene: dict[str, list[dict]] = {}
    scene_order: list[str] = []
    for s in scenes or []:
        if not isinstance(s, dict):
            continue
        no = str(s.get("scene_no") or "")
        if no and no not in by_scene:
            by_scene[no] = []
            scene_order.append(no)
    leftovers: list[dict] = []
    for shot in shots or []:
        if not isinstance(shot, dict):
            continue
        no = str(shot.get("scene_no") or "")
        if no and no in by_scene:
            by_scene[no].append(shot)
        else:
            leftovers.append(shot)
    for rows in by_scene.values():
        rows.sort(key=lambda x: int(x.get("idx") or 0))
    leftovers.sort(key=lambda x: int(x.get("idx") or 0))

    def speaker(shot: dict) -> str:
        lines = []
        for ln in _lines_of(shot.get("lines")):
            sid = int(ln.get("speaker_asset_id") or 0)
            who = "旁白" if sid == 0 else names.get(sid, f"未知角色{sid}")
            text = str(ln.get("text") or "").strip()
            if text:
                lines.append(f"  {who}：{text}")
        return "\n".join(lines)

    def shot_block(shot: dict) -> str:
        idx_no = int(shot.get("idx") or 0)
        dur = int(shot.get("duration_sec") or 0)
        head = f"镜{idx_no}" + (f"（{dur} 秒）" if dur else "")
        body = speaker(shot)
        return head + ("\n" + body if body else "")

    out: list[str] = [f"第{int(idx or 0)}集 {str(title or '').strip()}".strip()]
    scene_text = {str(s.get("scene_no") or ""): s for s in scenes or []
                  if isinstance(s, dict)}

    def emit_scene(no: str, header: str, content: str, rows: list[dict]) -> None:
        out.append("")
        out.append(header)
        if content.strip():
            out.append(content.strip())
        for shot in rows:
            block = shot_block(shot)
            if block.strip():
                out.append(block)

    for no in scene_order:
        s = scene_text.get(no) or {}
        raw = s.get("content") or s.get("time") or ""
        header = f"【场 {no}" + (f"｜{s.get('time')}" if s.get("time") else "") + "】"
        emit_scene(no, header, str(raw), by_scene.get(no) or [])
    if leftovers:
        emit_scene("__solo__", "【未分场镜头】", "", leftovers)
    return "\n".join(out).strip() + "\n"


async def render_episode_script(s, drama_id: str, episode_id: str) -> str:
    """从 DB 读一集并渲染可读剧本；集不属于该项目/不存在返回空串。"""
    ep = await s.get(DramaEpisode, str(episode_id))
    if ep is None or str(getattr(ep, "drama_id", "")) != str(drama_id):
        return ""
    shots = list((await s.execute(
        select(DramaShot).where(DramaShot.episode_id == str(episode_id))
        .order_by(DramaShot.idx)
    )).scalars().all())
    assets = list((await s.execute(
        select(DramaAsset).where(DramaAsset.drama_id == str(drama_id))
    )).scalars().all())
    names = _name_map(assets)
    return render_script_text(
        title=str(getattr(ep, "title", "") or ""),
        idx=int(getattr(ep, "idx", 0) or 0),
        scenes=scenes_mod.load_scenes(getattr(ep, "scenes_json", None)),
        shots=[{
            "idx": int(getattr(r, "idx", 0) or 0),
            "scene_no": str(getattr(r, "scene_no", "") or ""),
            "duration_sec": int(getattr(r, "duration_sec", 0) or 0),
            "lines": _lines_of(getattr(r, "lines_json", None)),
        } for r in shots],
        names=names,
    )