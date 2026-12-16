"""配音：逐镜逐句 TTS + 拼接 + 响度（§8.4）。stale 镜优先，ready 跳过。"""
from __future__ import annotations

import logging
from pathlib import Path

from sqlalchemy import select

from ...core.config import settings
from ...core.mp3_util import concat_mp3_files, make_silent_mp3, mp3_duration_ms
from ...db.models import DramaAsset, DramaEpisode, DramaShot
from ...db.session import get_session_factory
from .archive import archive_in_background, set_shot_key
from .freeze import ensure_project_writable
from .usage import check_budget, estimate_cost, record_usage
from .util import jload

logger = logging.getLogger(__name__)

_SENTENCE_GAP_MS = 250
_PARAGRAPH_GAP_MS = 1500


def _audio_fit_note(duration_ms: int, shot_ms: int) -> str | None:
    """对白容量校验：超长（>90% 镜长）/ 过短（<30% 镜长）返回人读标注。"""
    if shot_ms <= 0 or duration_ms <= 0:
        return None
    if duration_ms > shot_ms * 0.9:
        return f"配音超长 {duration_ms / 1000:.1f}s / 镜头 {shot_ms / 1000:.1f}s"
    if duration_ms < shot_ms * 0.3:
        return (
            f"配音过短 {duration_ms / 1000:.1f}s / 镜头 {shot_ms / 1000:.1f}s，可能台词缺失"
        )
    return None


async def _voice_settings_map(drama_id: str, narrator_voice_id: str | None) -> dict[int, dict]:
    """asset_id → {voice_id, speed, pitch}（0=旁白）。"""
    factory = get_session_factory()
    async with factory() as s:
        rows = (await s.execute(select(DramaAsset).where(DramaAsset.drama_id == drama_id))).scalars().all()
    mapping: dict[int, dict] = {
        0: {"voice_id": narrator_voice_id or "", "speed": 1.0, "pitch": 0.0},
    }
    for a in rows:
        if a.kind == "character" and a.voice_id:
            mapping[a.id] = {
                "voice_id": a.voice_id,
                "speed": float(a.voice_speed) if a.voice_speed else 1.0,
                "pitch": float(a.voice_pitch) if a.voice_pitch else 0.0,
            }
    return mapping


async def _performance_map(drama_id: str) -> dict[int, str]:
    """角色 id → 表演提示（§8.4）：语言风格 / 破绽 / 被逼急 / 称呼规则。"""
    factory = get_session_factory()
    async with factory() as s:
        rows = (await s.execute(
            select(DramaAsset).where(
                DramaAsset.drama_id == drama_id, DramaAsset.kind == "character",
            )
        )).scalars().all()
    out: dict[int, str] = {}
    for a in rows:
        profile = jload(a.profile_json, {})
        bits = []
        if profile.get("speech_style"):
            bits.append(f"语言风格：{profile['speech_style']}")
        if profile.get("speech_flaw"):
            bits.append(f"说话破绽：{profile['speech_flaw']}")
        if profile.get("under_pressure"):
            bits.append(f"被逼急时：{profile['under_pressure']}")
        if profile.get("addressing_rules"):
            bits.append(f"称呼规则：{profile['addressing_rules']}")
        if bits:
            out[a.id] = "；".join(bits)
    return out


def _trim_chunks_to_shot(
    chunks: list[bytes], durs: list[int], shot_ms: int, gap_ms: int,
) -> tuple[list[bytes], list[int], int]:
    """按整句边界裁到镜长：保留能完整放下的前 N 句，返回 (chunks,durs,丢弃句数)。"""
    kept_chunks: list[bytes] = []
    kept_durs: list[int] = []
    used = 0
    for chunk, dur in zip(chunks, durs):
        extra = max(0, int(dur)) + (gap_ms if kept_chunks else 0)
        if used + extra > shot_ms:
            break
        kept_chunks.append(chunk)
        kept_durs.append(max(0, int(dur)))
        used += extra
    return kept_chunks, kept_durs, max(0, len(chunks) - len(kept_chunks))


async def synthesize_shot(
    drama_id: str, owner_user_id: int | None, shot_id: int,
    narrator_voice_id: str | None,
) -> None:
    """合成单镜音频：逐句 TTS + 句间静音 + 拼接。失败标 failed，不抛。"""
    from ...ai.factory import get_tts
    from ...ai.image_context import media_gen_context

    factory = get_session_factory()
    # W246：冻结项目拒绝配音（在拿到 TTS provider 之前）
    async with factory() as s:
        await ensure_project_writable(s, drama_id, "配音生成")
    tts = get_tts()
    perf_map = await _performance_map(drama_id)
    async with factory() as s:
        shot = await s.get(DramaShot, shot_id)
        if shot is None:
            return
        voice_map = await _voice_settings_map(drama_id, narrator_voice_id)
        lines = jload(shot.lines_json, []) or []
        await check_budget(s, drama_id)

    chunks: list[bytes] = []
    durs: list[int] = []
    total_chars = 0
    for i, line in enumerate(lines):
        text = (line.get("text") or "").strip()
        if not text:
            continue
        speaker = int(line.get("speaker_asset_id") or 0)
        cfg = voice_map.get(speaker) or voice_map.get(0) or {}
        voice_id = cfg.get("voice_id") or ""
        if not voice_id:
            raise RuntimeError(f"台词无可用音色（speaker_asset_id={speaker}），请先在设定页绑定角色音色")
        emotion = line.get("emotion") or "calm"
        # 表演提示只对角色台词下发（旁白 speaker=0 无角色设定）
        instruction = perf_map.get(speaker) if speaker else None
        try:
            # LibTV CLI 需要 drama 上下文来定位画布（对其它 provider 无副作用）
            with media_gen_context(drama_id=drama_id, request_key=f"tts_{shot_id}", kind="tts"):
                mp3, dur = await tts.synthesize_to_bytes(
                    text, voice_id, emotion=emotion,
                    speed=float(cfg.get("speed") or 1.0),
                    pitch=float(cfg.get("pitch") or 0.0),
                    instruction_text=instruction,
                )
        except Exception as e:  # noqa: BLE001
            await _mark_shot_audio_failed(shot_id, f"{type(e).__name__}: {e}")
            return
        chunks.append(mp3)
        durs.append(int(dur or 0) or (mp3_duration_ms(mp3) or 0))
        total_chars += len(text)
    if not chunks:
        await _mark_shot_audio_failed(shot_id, "该镜无台词")
        return

    speech_ms = sum(d for d in durs if d > 0)
    shot_ms = max(1, int(shot.duration_sec or 5) * 1000)
    # 超长防护：台词本身超过镜长 110% 时不能静默 ready（合成会 atrim 砍台词）。
    # 优先按整句边界裁掉尾部句子；第一句都放不下则明确 failed，不落 ready。
    overlong_unfixable = False
    trim_note = ""
    if speech_ms > shot_ms * 1.1:
        kept_chunks, kept_durs, dropped_n = _trim_chunks_to_shot(
            chunks, durs, shot_ms, _SENTENCE_GAP_MS,
        )
        if kept_chunks:
            chunks, durs = kept_chunks, kept_durs
            speech_ms = sum(durs)
            trim_note = (
                f"配音超长 {sum(durs) / 1000:.1f}s / 镜头 {shot_ms / 1000:.1f}s，"
                f"已按句边界裁掉后 {dropped_n} 句"
            )
            logger.warning(
                "[drama] 配音超长，按句边界裁到镜长 shot=%s 原 %dms → %dms，丢弃 %d 句",
                shot_id, int(shot_ms * 1.1), speech_ms, dropped_n,
            )
        else:
            overlong_unfixable = True
            trim_note = (
                f"配音超长 {speech_ms / 1000:.1f}s / 镜头 {shot_ms / 1000:.1f}s，"
                "单句已超过镜长，无法按句裁切；请缩短台词或加长镜头"
            )

    # 语音时长铺满整镜：一场一镜 25 秒里只念 12 秒会让后半场变成静默死画面。
    # 台词之间均摊剩余时长（上限 5 秒/处），单句则尾部留白补足。
    gap_ms = _SENTENCE_GAP_MS
    if speech_ms and len(chunks) > 1:
        room = shot_ms - speech_ms - _SENTENCE_GAP_MS * (len(chunks) - 1)
        if room > 0:
            gap_ms = min(5000, _SENTENCE_GAP_MS + room // (len(chunks) - 1))
    parts: list[bytes] = []
    for i, mp3 in enumerate(chunks):
        parts.append(mp3)
        if i < len(chunks) - 1:
            parts.append(make_silent_mp3(gap_ms))
    merged = concat_mp3_files(*parts)
    if len(chunks) == 1 and speech_ms and shot_ms - speech_ms > 300:
        merged = concat_mp3_files(merged, make_silent_mp3(min(shot_ms - speech_ms, 30000)))
    # 容量标注看「纯语音时长」，不看补白后的成品：补白是为了音画同长，
    # 但「台词太少撑不满镜头」仍是要给内容侧的 QC 信号。
    speech_only_ms = speech_ms + _SENTENCE_GAP_MS * max(0, len(chunks) - 1)

    base = Path(settings.DATA_DIR) / "drama" / drama_id / "audio"
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"shot_{shot_id}.mp3"
    path.write_bytes(merged)
    duration_ms = mp3_duration_ms(merged)

    async with factory() as s:
        shot = await s.get(DramaShot, shot_id)
        if shot is None:
            return
        shot.audio_path = str(path)
        if overlong_unfixable:
            # 保留成品文件供人工试听，但不标 ready，避免合成静默截断台词
            shot.audio_status = "failed"
            shot.audio_warn = trim_note
            shot.error = trim_note
            await s.commit()
            logger.warning("[drama] 配音超长不可裁，已标 failed shot=%s: %s",
                           shot_id, trim_note)
            return
        shot.audio_status = "ready"
        shot.error = None
        if trim_note:
            shot.audio_warn = trim_note
        shot_ms = int(shot.duration_sec or 5) * 1000
        note = _audio_fit_note(speech_only_ms or duration_ms, shot_ms)
        if trim_note:
            shot.audio_warn = trim_note
        else:
            shot.audio_warn = note
        if note:
            logger.warning(
                "[drama] 配音容量告警 shot=%s dur_ms=%d shot_ms=%d：%s",
                shot_id, duration_ms, shot_ms, note,
            )
        cost = estimate_cost("tts", chars=total_chars, calls=len(lines))
        await record_usage(
            s, drama_id=drama_id, episode_id=shot.episode_id, stage="tts", model="tts",
            kind="tts", calls=len(lines), chars=total_chars, cost_cny=cost,
            owner_user_id=owner_user_id,
        )
        await s.commit()
    archive_in_background(
        drama_id, "audio", path, filename=path.name,
        on_key=lambda k: set_shot_key(shot_id, "audio_key", k),
    )
    logger.info("[drama] 分镜配音完成 shot=%s dur_ms=%s", shot_id, duration_ms)


async def _mark_shot_audio_failed(shot_id: int, error: str) -> None:
    factory = get_session_factory()
    async with factory() as s:
        shot = await s.get(DramaShot, shot_id)
        if shot is not None:
            shot.audio_status = "failed"
            shot.error = (error or "")[:500]
            await s.commit()


async def skip_episode_tts(
    drama_id: str, owner_user_id: int | None, episode_id: str,
) -> dict:
    """TTS 关闭时的占位执行：不合成，待配音镜标 skipped，并放行后续 video/compose 阶段。

    已 ready 的旧音轨不动（老集照常可用）；只把 pending/failed/stale 标成 skipped。
    """
    factory = get_session_factory()
    async with factory() as s:
        shots = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == episode_id).order_by(DramaShot.idx)
        )).scalars().all()
        ready = 0
        skipped = 0
        for shot in shots:
            if shot.audio_status == "ready" and shot.audio_path:
                ready += 1
                continue
            shot.audio_status = "skipped"
            skipped += 1
        episode = await s.get(DramaEpisode, episode_id)
        if episode is not None:
            episode.error = None
            # 阶段依赖里 video/compose 要求 voiced；配音关闭时视为「无需配音」已就绪
            episode.status = "voiced"
        await s.commit()
        total = len(shots)
    logger.info(
        "[drama] TTS 已关闭（DRAMA_TTS_ENABLED=false），跳过配音 ep=%s ready=%d skipped=%d",
        episode_id[:8], ready, skipped,
    )
    return {"ready": ready, "skipped": skipped, "total": total, "tts_disabled": True}


async def generate_episode_tts(
    drama_id: str, owner_user_id: int | None, episode_id: str,
    narrator_voice_id: str | None,
) -> dict:
    """逐镜配音（stale/failed 优先，ready 跳过）；写回集时长与 voiced 状态。"""
    factory = get_session_factory()
    async with factory() as s:
        # W246：冻结守卫（整集配音）
        await ensure_project_writable(s, drama_id, "配音生成")
        shots = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == episode_id).order_by(DramaShot.idx)
        )).scalars().all()
        await check_budget(s, drama_id)

    todo = [s for s in shots if s.audio_status in ("pending", "failed", "stale")]
    for shot in todo:
        await synthesize_shot(drama_id, owner_user_id, shot.id, narrator_voice_id)

    async with factory() as s:
        latest = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == episode_id)
        )).scalars().all()
        episode = await s.get(DramaEpisode, episode_id)
        total_sec = 0
        ready = 0
        failed = 0
        for x in latest:
            if x.audio_path and x.audio_status == "ready":
                try:
                    total_sec += round(mp3_duration_ms(Path(x.audio_path).read_bytes()) / 1000)
                except OSError:
                    pass
                ready += 1
            elif x.audio_status == "failed":
                failed += 1
        if episode is not None:
            episode.duration_actual_sec = total_sec or None
            if ready >= len(latest) - failed and failed == 0 and latest:
                episode.status = "voiced"
            episode.error = None
        await s.commit()
    return {"ready": ready, "failed": failed, "total": len(latest)}
