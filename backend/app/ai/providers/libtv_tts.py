"""LibTV Seed Audio TTS provider（W77）：CLI audio 节点出人声，ffmpeg 转 MP3。

实测约束（2026-12-09，CLI v1.2.0 + Seed Audio 1.5）：
- `node create -t audio -s "model=Seed Audio 1.5" ... --run`，提交后同步阻塞到终态；
- **`force_instrumental` 必须显式 0**：schema 默认 1 是纯音乐，出不来人声；
- `voiceCard=libtv_v_seed15_original_NN`（01..48）；
- 产物为 wav（44.1kHz 立体声），下载后转 32kHz 单声道 MP3；
- 语速约 4.1 字/秒（33 字≈7.99s / 41 字≈9.58s）。

音色映射依据（F0 实测）：13/15≈162-164（青年）、11/14/16/18≈144-146（成熟）、
12 最低 126.3、21-25 女声 246-275；没有真正的老年男声，老年只能用低 F0 的 12 近似。
"""
from __future__ import annotations

import asyncio
import logging
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

from ...core.config import settings
from ..base import BaseTTSProvider
from ..image_context import current_drama_id
from .libtv_cli import (
    LibTVCliError, ensure_project_uuid, new_node_name, pick_downloaded,
    run_libtv, watermark_flag,
)

logger = logging.getLogger(__name__)

MODEL = "Seed Audio 1.5"
_MAX_TEXT = 2000  # schema prompt maxLength
_AUDIO_SUFFIXES = (".wav", ".mp3", ".m4a", ".flac")

#: minimax 音色名 → seed15 音色 ID。按 F0 梯度归类（见模块 docstring），不按名字猜。
MINIMAX_TO_SEED15: dict[str, str] = {
    # --- 青年 / 少年（男）：F0 偏高、清亮 ---
    "male-qn-qingse": "libtv_v_seed15_original_15",
    "male-qn-qingse-jingpin": "libtv_v_seed15_original_15",
    "male-qn-daxuesheng": "libtv_v_seed15_original_13",
    "male-qn-daxuesheng-jingpin": "libtv_v_seed15_original_13",
    "Chinese (Mandarin)_Pure-hearted_Boy": "libtv_v_seed15_original_13",
    "Chinese (Mandarin)_Straightforward_Boy": "libtv_v_seed15_original_13",
    "Chinese (Mandarin)_Gentle_Youth": "libtv_v_seed15_original_15",
    "Chinese (Mandarin)_Unrestrained_Young_Man": "libtv_v_seed15_original_13",
    "Chinese (Mandarin)_Southern_Young_Man": "libtv_v_seed15_original_13",
    "Chinese (Mandarin)_Sincere_Adult": "libtv_v_seed15_original_15",
    "chunzhen_xuedi": "libtv_v_seed15_original_13",
    "junlang_nanyou": "libtv_v_seed15_original_15",
    "bingjiao_didi": "libtv_v_seed15_original_13",
    "clever_boy": "libtv_v_seed15_original_13",
    "cute_boy": "libtv_v_seed15_original_13",
    "Chinese (Mandarin)_Stubborn_Friend": "libtv_v_seed15_original_15",
    # --- 青年清冷（男）：F0 略高但音色冷 ---
    "lengdan_xiongzhang": "libtv_v_seed15_original_05",
    "male-qn-jingying": "libtv_v_seed15_original_05",
    "male-qn-jingying-jingpin": "libtv_v_seed15_original_05",
    "male-qn-badao": "libtv_v_seed15_original_11",
    "male-qn-badao-jingpin": "libtv_v_seed15_original_11",
    "badao_shaoye": "libtv_v_seed15_original_11",
    # --- 成熟中年（男）：F0 144-146 ---
    "Chinese (Mandarin)_Reliable_Executive": "libtv_v_seed15_original_11",
    "Chinese (Mandarin)_Gentleman": "libtv_v_seed15_original_14",
    "Chinese (Mandarin)_Male_Announcer": "libtv_v_seed15_original_14",
    "Chinese (Mandarin)_Radio_Host": "libtv_v_seed15_original_16",
    "Chinese (Mandarin)_Lyrical_Voice": "libtv_v_seed15_original_14",
    # --- 老年（男）：最低 F0 126.3，只能近似 ---
    "Chinese (Mandarin)_Humorous_Elder": "libtv_v_seed15_original_12",
    "Chinese (Mandarin)_Kind-hearted_Elder": "libtv_v_seed15_original_12",
    # --- 女声：21-25 实测 246-275 ---
    "female-shaonv": "libtv_v_seed15_original_21",
    "female-shaonv-jingpin": "libtv_v_seed15_original_21",
    "female-tianmei": "libtv_v_seed15_original_22",
    "female-tianmei-jingpin": "libtv_v_seed15_original_22",
    "female-chengshu": "libtv_v_seed15_original_24",
    "female-chengshu-jingpin": "libtv_v_seed15_original_24",
    "female-yujie": "libtv_v_seed15_original_25",
    "female-yujie-jingpin": "libtv_v_seed15_original_25",
    "Chinese (Mandarin)_News_Anchor": "libtv_v_seed15_original_23",
    "Chinese (Mandarin)_Mature_Woman": "libtv_v_seed15_original_25",
    "Chinese (Mandarin)_Kind-hearted_Antie": "libtv_v_seed15_original_23",
    "Chinese (Mandarin)_HK_Flight_Attendant": "libtv_v_seed15_original_22",
    "Chinese (Mandarin)_Warm_Bestie": "libtv_v_seed15_original_24",
    "Chinese (Mandarin)_Sweet_Lady": "libtv_v_seed15_original_22",
    "Chinese (Mandarin)_Wise_Women": "libtv_v_seed15_original_25",
    "Chinese (Mandarin)_Gentle_Senior": "libtv_v_seed15_original_24",
    "Chinese (Mandarin)_Warm_Girl": "libtv_v_seed15_original_21",
    "Chinese (Mandarin)_Crisp_Girl": "libtv_v_seed15_original_21",
    "Chinese (Mandarin)_Soft_Girl": "libtv_v_seed15_original_21",
    # --- 中性/机械 ---
    "Robot_Armor": "libtv_v_seed15_original_16",
    "Chinese (Mandarin)_Cute_Spirit": "libtv_v_seed15_original_16",
    "cartoon_pig": "libtv_v_seed15_original_16",
    "Arrogant_Miss": "libtv_v_seed15_original_23",
    "diadia_xuemei": "libtv_v_seed15_original_21",
    "danya_xuejie": "libtv_v_seed15_original_24",
    "tianxin_xiaoling": "libtv_v_seed15_original_22",
    "qiaopi_mengmei": "libtv_v_seed15_original_21",
    "wumei_yujie": "libtv_v_seed15_original_25",
    "lovely_girl": "libtv_v_seed15_original_21",
}

#: emotion → expression（schema 只有 平静/自然/丰富 三档）
EMOTION_TO_EXPRESSION = {
    "calm": "平静", "tense": "平静", "sad": "平静", "fearful": "平静",
    "happy": "丰富", "surprised": "丰富", "angry": "丰富",
    "disgusted": "自然",
}


def map_voice_id(voice_id: str) -> str:
    """任意 drama 音色 id → seed15 voiceCard。

    支持：seed15 原样 / `libtv:` 前缀 / `minimax:` 前缀 / 裸 minimax 名。
    """
    raw = str(voice_id or "").strip()
    if not raw:
        raise LibTVCliError("LibTV 配音需要音色 id（voice_id 为空）")
    if ":" in raw and not raw.startswith("libtv_v_seed15_"):
        prefix, rest = raw.split(":", 1)
        if prefix.lower() == "libtv":
            raw = rest.strip()
    if raw.startswith("libtv_v_seed15_original_"):
        return raw
    mapped = MINIMAX_TO_SEED15.get(raw)
    if mapped:
        return mapped
    lowered = raw.lower()
    if any(k in raw for k in ("大爷", "奶奶", "婆婆", "翁", "老")):
        return "libtv_v_seed15_original_12"
    if any(k in lowered for k in ("elder", "senior")) or any(k in raw for k in ("爷爷",)):
        return "libtv_v_seed15_original_12"
    if "female" in lowered or any(k in raw for k in ("女", "妹", "姐", "婶", "娘")):
        return "libtv_v_seed15_original_24"
    if any(k in raw for k in ("童", "弟", "少年", "少女")):
        return "libtv_v_seed15_original_13"
    # 未知男声：成熟中年档（比少年更不易错配）
    return "libtv_v_seed15_original_11"


def _speed_percent(speed: float) -> int:
    """1.0 → 0；schema speech_rate 范围 -50..100。"""
    pct = int(round((float(speed or 1.0) - 1.0) * 100))
    return max(-50, min(100, pct))


def _pitch_semitones(pitch: float) -> int:
    """半音直接映射；schema pitch_rate 范围 -12..12。"""
    val = int(round(float(pitch or 0.0)))
    return max(-12, min(12, val))


def _expression(emotion: str, instruction_text: str | None = None) -> str:
    value = str(emotion or "calm").strip().lower()
    if value in EMOTION_TO_EXPRESSION:
        return EMOTION_TO_EXPRESSION[value]
    text = (instruction_text or "").strip()
    if text:
        if any(k in text for k in ("激动", "愤怒", "兴奋", "哭", "喊")):
            return "丰富"
        if any(k in text for k in ("平静", "克制", "冷静")):
            return "平静"
    return "自然"


def _ffprobe_ms(path: Path) -> int:
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nokey=1:noprint_wrappers=1", str(path)],
        capture_output=True, text=True, timeout=30,
    )
    try:
        return int(round(float((proc.stdout or "0").strip()) * 1000))
    except (TypeError, ValueError):
        return 0


def _to_mp3(wav: bytes, work: Path) -> bytes:
    src = work / "in.wav"
    dst = work / "out.mp3"
    src.write_bytes(wav)
    proc = subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src),
         "-codec:a", "libmp3lame", "-b:a", "128k", "-ar", "32000", "-ac", "1",
         str(dst)],
        capture_output=True, text=True, timeout=120,
    )
    if proc.returncode != 0 or not dst.is_file() or dst.stat().st_size == 0:
        raise LibTVCliError(f"LibTV 配音转 MP3 失败：{(proc.stderr or '')[-400:]}")
    return dst.read_bytes()


class LibTVTTSProvider(BaseTTSProvider):
    name = "libtv"
    provider = "libtv"

    async def list_voices(self) -> list[dict]:
        """Seed15 音色卡（01..48）；只对实测已知的 11-25 标性别。"""
        out: list[dict] = []
        for n in range(1, 49):
            vid = f"libtv_v_seed15_original_{n:02d}"
            gender = "unknown"
            if 11 <= n <= 20:
                gender = "male"
            elif 21 <= n <= 25:
                gender = "female"
            out.append({
                "id": vid, "name": f"Seed Audio 音色 {n:02d}",
                "gender": gender, "description": "LibTV Seed Audio 1.5",
            })
        return out

    async def synthesize_to_bytes(
        self, text: str, voice_id: str, *, emotion: str = "calm",
        speed: float = 1.0, pitch: float = 0.0,
        instruction_text: str | None = None, speaker_style: str | None = None,
    ) -> tuple[bytes, int]:
        body = (text or "").strip()
        if not body:
            raise LibTVCliError("LibTV 配音文本为空")
        if len(body) > _MAX_TEXT:
            raise LibTVCliError(f"LibTV 配音文本超过模型上限 {_MAX_TEXT} 字")
        drama_id = current_drama_id()
        if not drama_id:
            raise LibTVCliError("LibTV 配音需要 drama 上下文（无法确定画布）")
        project_uuid = await ensure_project_uuid(drama_id)
        node_name = new_node_name("ab_tts", drama_id, "")
        voice = map_voice_id(voice_id)
        expression = _expression(emotion, instruction_text)

        work = Path(tempfile.mkdtemp(prefix="libtv_tts_"))
        try:
            args = [
                "node", "create", node_name, "-t", "audio",
                "-p", project_uuid,
                "-s", f"model={MODEL}",
                # 必须 0：默认 1 是「纯音乐」，出不来人声
                "-s", "force_instrumental=0",
                "-s", "language=zh",
                "-s", f"voiceCard={voice}",
                "-s", f"expression={expression}",
                "-s", f"speech_rate={_speed_percent(speed)}",
                "-s", f"pitch_rate={_pitch_semitones(pitch)}",
                "--prompt", body,
                "--run",
            ]
            timeout = float(getattr(settings, "LIBTV_TTS_TIMEOUT_SECONDS", 600) or 600)
            await run_libtv(args, timeout=timeout)

            out_dir = work / "out"
            out_dir.mkdir(parents=True, exist_ok=True)
            await run_libtv(
                ["download", "-n", node_name, "-p", project_uuid,
                 "-o", str(out_dir), "--watermark", await watermark_flag()],
                timeout=300,
            )
            path = pick_downloaded(out_dir, kinds=_AUDIO_SUFFIXES)
            source = path.read_bytes()
            mp3 = await asyncio.to_thread(_to_mp3, source, work)
            duration_ms = await asyncio.to_thread(_ffprobe_ms, work / "out.mp3")
            logger.info(
                "[libtv] TTS 合成完成 drama=%s voice=%s chars=%d ms=%d",
                drama_id[:8], voice, len(body), duration_ms,
            )
            return mp3, duration_ms
        finally:
            shutil.rmtree(work, ignore_errors=True)

    async def synthesize_to_file(
        self, text: str, voice_id: str, output_path: str, *, emotion: str = "calm",
        speed: float = 1.0, pitch: float = 0.0,
        instruction_text: str | None = None, speaker_style: str | None = None,
    ) -> tuple[str, int]:
        mp3, duration_ms = await self.synthesize_to_bytes(
            text, voice_id, emotion=emotion, speed=speed, pitch=pitch,
            instruction_text=instruction_text, speaker_style=speaker_style,
        )
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(mp3)
        return str(target), duration_ms