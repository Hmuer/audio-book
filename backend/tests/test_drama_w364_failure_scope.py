"""W364 P0：季级旧游标不得挂到「已就绪」的集上。

现场（W363 实测）：季任务 12-18 20:52 因第 23 集 110 秒（旧 ±10% 口径）置 blocked；
之后 30 集全部重跑成功（status=scripted）。旧 `_failure_view` 对非 failed 集**无条件**
回退季游标，于是 30 集 brief 全带同一条失败原因，面板出现「文本锁 就绪 30 · 失败 0」
紧接「失败 1 集：第 23 集（110 秒，超出 90±10%）」，而详情页没有这条失败。

新口径：季级游标只在「季任务当前 blocked ＋ 游标点的正是这一集 ＋ 这一集还没出文本」
时回传；其余一律 null，失败事实只认集级 `status/error`。
"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest

from backend.app.db.models import DramaEpisode
from backend.app.services.drama import EpisodeBriefContext, episode_brief


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _ep(i, *, status="scripted", text_status="scripted", error=None):
    return DramaEpisode(
        id=f"ep_{i:02d}", drama_id="d_1", idx=i, title=f"第 {i} 集", status=status,
        text_status=text_status, error=error, video_status="pending",
        created_at=_now(), updated_at=_now(),
    )


def _cursor(*, failed=None, phase="script", episode_id=None):
    return {
        "schema_version": "season-text/v1", "kind": "season_text",
        "phase": phase, "volume_index": 1, "episode_id": episode_id,
        "completed_episodes": [], "failed": failed,
        "updated_at": "2026-12-18T21:16:22Z",
    }


def _ctx(*, season_status="blocked", cursor=None):
    return EpisodeBriefContext(
        season_task_id="drama_task_a16e3ab6b035764c",
        season_status=season_status,
        season_cursor=cursor if cursor is not None else _cursor(),
    )


#: 现场那条旧记录：第 23 集 110 秒、旧 ±10% 文案，12-18 20:52
STALE_FAILED = {
    "episode_id": "ep_23", "phase": "script",
    "reason": "RuntimeError: 剧本生成失败：PrecheckBlocked: 第23集剧本自检未通过："
              "第23集·镜合计：各镜时长合计 110 秒，与目标 90 秒偏差超过 10%",
    "since": "2026-12-18T20:52:58Z",
}


# --------------------------------------------------------------------------- #
# ① 30 集全部 scripted → brief.failure 必须全为空
# --------------------------------------------------------------------------- #
def test_all_scripted_episodes_carry_no_season_failure():
    ctx = _ctx(season_status="blocked",
               cursor=_cursor(failed=STALE_FAILED, phase="shots"))
    briefs = [episode_brief(_ep(i), ctx) for i in range(1, 31)]
    assert all(b["failure"] is None for b in briefs), \
        [b["failure"] for b in briefs if b["failure"]]
    # 旧文案一个字段都不该漏出来
    assert not any("110 秒" in str(b.get("failure")) for b in briefs)
    # 文本状态仍是就绪（不能因为旧游标变 failed/paused）
    assert {b["text_state"] for b in briefs} == {"ready"}


def test_blocked_cursor_does_not_touch_other_completed_episodes():
    """第 23 集已经是 scripted：游标点它，也不得再给失败。"""
    ctx = _ctx(cursor=_cursor(failed=STALE_FAILED, phase="script",
                              episode_id="ep_23"))
    assert episode_brief(_ep(23), ctx)["failure"] is None


# --------------------------------------------------------------------------- #
# ② genuinely failed 的集仍带自己的集级原因（逐字来自 episode.error）
# --------------------------------------------------------------------------- #
def test_genuinely_failed_episode_keeps_own_reason():
    own = ("剧本生成失败：PrecheckBlocked: 第7集·对白预算：本集 18 句台词，"
           "目标 90 秒的上限是 8 句")
    ctx = _ctx(cursor=_cursor(failed=STALE_FAILED, phase="script",
                              episode_id="ep_23"))
    brief = episode_brief(_ep(7, status="failed", text_status="scripted", error=own), ctx)
    assert brief["failure"]["reason"] == own
    assert "110 秒" not in brief["failure"]["reason"]
    # 游标点的是别的集 → phase 取不到（不猜）
    assert brief["failure"]["phase"] is None
    assert brief["text_state"] == "failed"


def test_failed_episode_uses_cursor_phase_when_it_is_the_named_episode():
    ctx = _ctx(season_status="failed",
               cursor=_cursor(failed={**STALE_FAILED, "episode_id": "ep_23"},
                              phase="script", episode_id="ep_23"))
    brief = episode_brief(
        _ep(23, status="failed", text_status="draft", error="逐字原因"), ctx)
    assert brief["failure"]["reason"] == "逐字原因"
    assert brief["failure"]["phase"] == "script"


# --------------------------------------------------------------------------- #
# ③ 季级 blocked 且该集确实未完成 → 仍能看到原因
# --------------------------------------------------------------------------- #
def test_blocked_season_and_incomplete_episode_still_shows_reason(tmp_path=None):
    ctx = _ctx(cursor=_cursor(failed=STALE_FAILED, phase="script",
                              episode_id="ep_23"))
    brief = episode_brief(_ep(23, status="draft", text_status="draft"), ctx)
    assert brief["failure"] == {
        "phase": "script", "reason": STALE_FAILED["reason"],
        "since": "2026-12-18T20:52:58Z",
    }
    assert brief["text_state"] == "failed"  # 游标点的这一集，未出文本


def test_cursor_reason_only_for_the_episode_it_names():
    ctx = _ctx(cursor=_cursor(failed=STALE_FAILED, phase="script",
                              episode_id="ep_23"))
    # 第 24 集同样未完成，但游标点的不是它 → 不给第 23 集的原因
    assert episode_brief(_ep(24, status="draft", text_status="draft"), ctx)["failure"] is None


@pytest.mark.parametrize("season_status", ["success", "failed", "cancelled", "running"])
def test_season_cursor_failure_ignored_unless_blocked(season_status):
    ctx = _ctx(season_status=season_status,
               cursor=_cursor(failed=STALE_FAILED, phase="script",
                              episode_id="ep_23"))
    assert episode_brief(_ep(23, status="draft", text_status="draft"), ctx)["failure"] is None


def test_failed_without_error_falls_back_to_cursor_when_incomplete():
    """集 status=failed 但没有 error（老数据）时，仍允许游标兜底。"""
    ctx = _ctx(cursor=_cursor(failed=STALE_FAILED, phase="script",
                              episode_id="ep_23"))
    brief = episode_brief(_ep(23, status="failed", text_status=None, error=None), ctx)
    assert brief["failure"]["reason"] == STALE_FAILED["reason"]