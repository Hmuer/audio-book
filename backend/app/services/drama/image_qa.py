"""确定性图像质检接入（W213 · 契约 §D/§E 的可用子集）。

只接**确定性可判**的规则（依据 `verify/w195_vision_qa/report-v3.md`、
`verify/w211_ocr/report.md`），不把弱信号接成阻断：

| 规则 | 判定 | 动作 |
|---|---|---|
| IQ1 规格（坏文件/无法解码/分辨率/宽高比） | `fail` | 该镜 `blocked`，**不自动重试** |
| IQ5 同图复用（dpr dHash + MAE，精确率 1.00） | `fail` | 带原因重试重出（新 seed + 反重复提示），超限 `blocked` |
| IQ2 黑/过曝、IQ3 模糊 | `warn` | 只进 `image_qa_json`，不阻断不重试 |
| 文字字面核对（prompt 有「…」时 OCR 覆盖率 <60%） | `warn` | 不阻断；OCR 不可用同样降级 warn |
| IQ4 颜色 / IQ6 文字区 / 视觉模型元素/位置/角色 | 未接 | 评测不可用或需标定（见交付报告） |

计数口径（契约 §E.1）：`drama_shots.image_attempt` 只统计 `quality_rejected` 引起的
**自动**重试；`drama_episodes.quality_retry_count` 为本集累计；人工重跑不增计数但照常记账。
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import select

from ...core.config import settings
from ...db.models import DramaAsset, DramaEpisode, DramaShot, DramaShotCandidate
from . import image_qa_rules as rules
from .util import sha256_short

logger = logging.getLogger(__name__)

#: 契约 §D.1 的 schema 版本（本模块只填确定性规则能给出的字段）
SCHEMA_VERSION = "image-qa/v1"

LEVEL_FAIL = "fail"
LEVEL_WARN = "warn"

#: 允许出现在 `issues[].code` 的枚举（契约 §D.1）；确定性规则统一归到 other
ISSUE_OTHER = "other"

_QUOTED_RE = re.compile(r"[「『“\"]([^」』”\"\n]{2,40})[」』”\"]")
_TITLE_KEYS = ("image_prompt", "video_prompt", "scene_desc")

class ComposeMediaInvalid(RuntimeError):
    """合成前闸门：有镜头缺可用画面/被质检 blocked（不静默丢镜）。"""


#: 进程内图片签名缓存：(path, mtime_ns, size) → rules.thumbnail_signature
_SIG_CACHE: dict[str, tuple[int, int, dict]] = {}
_MAX_SIG_CACHE = 400

_OCR_IMPL: Any = None  # None=未探测；False=不可用；"rapidocr"/"tesseract"=可用


# ---------------------------------------------------------------------------
# 配置读取（默认值写死在 core/config.py，均可 env 覆盖）
# ---------------------------------------------------------------------------

def qa_enabled() -> bool:
    return bool(getattr(settings, "DRAMA_IMAGE_QA_ENABLED", True))


def limits_for(asset_ids, character_ids: set[int] | None = None) -> dict:
    """单镜/整集上限。多人同框（asset_ids 里的角色 ≥2）按 4 次，其余 3 次（§E.1）。"""
    try:
        ids = {int(x) for x in (asset_ids or [])}
    except (TypeError, ValueError):
        ids = set()
    if character_ids is not None:
        ids &= {int(x) for x in character_ids}
    multi = len(ids) >= 2
    per_shot = int(getattr(settings, "DRAMA_IMAGE_QA_MAX_RETRIES_PER_SHOT_MULTI", 4)
                   if multi else
                   getattr(settings, "DRAMA_IMAGE_QA_MAX_RETRIES_PER_SHOT", 3))
    return {
        "multi_character": multi,
        "per_shot": max(1, per_shot),
        "per_episode": max(1, int(getattr(
            settings, "DRAMA_IMAGE_QA_MAX_RETRIES_PER_EPISODE", 12))),
    }


# ---------------------------------------------------------------------------
# 文字字面核对（OCR，零 API）
# ---------------------------------------------------------------------------

def quoted_literals(text: str) -> list[str]:
    """prompt 里明确要求出现的字面文本（「…」/『…』/引号内，2–40 字）。"""
    out: list[str] = []
    for m in _QUOTED_RE.finditer(text or ""):
        val = m.group(1).strip()
        if val and val not in out:
            out.append(val)
    return out


def _probe_ocr() -> Any:
    global _OCR_IMPL
    if _OCR_IMPL is not None:
        return _OCR_IMPL
    try:  # 优先 RapidOCR（W211 实测 0.64s/张、2x 可读；生产未装则跳过）
        from rapidocr_onnxruntime import RapidOCR  # type: ignore

        _OCR_IMPL = rapidocr_factory = ("rapidocr", RapidOCR)
        return rapidocr_factory
    except Exception:  # noqa: BLE001 - 没装就是没装，不许崩
        pass
    if shutil.which("tesseract"):
        _OCR_IMPL = ("tesseract", None)
        return _OCR_IMPL
    _OCR_IMPL = False
    return _OCR_IMPL


def ocr_text(image_path: str | Path, *, timeout: int = 12) -> tuple[bool, str]:
    """返回 `(available, text)`；不可用/失败 → `(False, "")`，调用方降级为 warn。"""
    impl = _probe_ocr()
    if not impl:
        return False, ""
    p = Path(image_path)
    if not p.is_file():
        return False, ""
    try:
        if impl[0] == "rapidocr":
            engine = impl[1]()
            result, _ = engine(str(p))
            texts = [str(row[1]) for row in (result or []) if len(row) > 1]
            return True, "".join(texts)
        proc = subprocess.run(
            ["tesseract", str(p), "stdout", "-l", "chi_sim+eng", "--psm", "6"],
            capture_output=True, text=True, timeout=timeout,
        )
        if proc.returncode != 0:
            return False, ""
        return True, proc.stdout or ""
    except Exception as e:  # noqa: BLE001 - OCR 失败只降级，不影响出片
        logger.info("[drama.qa] OCR 不可用 %s: %s: %s", p, type(e).__name__, e)
        return False, ""


def _normalize_chars(text: str) -> list[str]:
    return [ch for ch in (text or "") if ch.isalnum()]


def text_coverage(expected: str, found: str) -> float:
    """字面覆盖率：期望字符中在 OCR 结果里出现过的占比（多重集，0–1）。"""
    want = _normalize_chars(expected)
    if not want:
        return 1.0
    pool: dict[str, int] = {}
    for ch in _normalize_chars(found):
        pool[ch] = pool.get(ch, 0) + 1
    hit = 0
    for ch in want:
        if pool.get(ch, 0) > 0:
            pool[ch] -= 1
            hit += 1
    return hit / len(want)


# ---------------------------------------------------------------------------
# 同图复用签名（IQ5）
# ---------------------------------------------------------------------------

def image_signature(path: str | Path) -> dict | None:
    """带缓存的缩略签名；解码失败返回 None（由 IQ1 先判坏文件）。"""
    p = Path(path)
    try:
        st = p.stat()
    except OSError:
        return None
    key = str(p.resolve())
    cached = _SIG_CACHE.get(key)
    if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]
    try:
        sig = rules.thumbnail_signature(rules.to_gray(rules.decode_rgb24(p)))
    except Exception as e:  # noqa: BLE001 - 坏图交给 IQ1
        logger.info("[drama.qa] 签名解码失败 %s: %s", p, e)
        return None
    if len(_SIG_CACHE) >= _MAX_SIG_CACHE:
        _SIG_CACHE.clear()
    _SIG_CACHE[key] = (st.st_mtime_ns, st.st_size, sig)
    return sig


# ---------------------------------------------------------------------------
# 判定
# ---------------------------------------------------------------------------

@dataclass
class QAResult:
    status: str = rules.LEVEL_UNKNOWN       # pass / fail / unknown / skipped
    issues: list[dict] = field(default_factory=list)
    gates: list[dict] = field(default_factory=list)
    retryable: bool = False                  # 只有 IQ5（同图复用）值得重出
    codes: list[str] = field(default_factory=list)
    signature: dict | None = None
    ocr: dict = field(default_factory=dict)

    def as_dict(self, *, prompt_hash: str = "", ref_manifest_hash: str = "",
                model: str | None = None, created_at: str | None = None) -> dict:
        return {
            "schema_version": SCHEMA_VERSION,
            "status": self.status,
            "issues": self.issues,
            "missing_elements": [],
            "position_issue": None,
            "color_issue": None,
            "character_match_score": None,
            "character_match": None,
            "model": model,
            "prompt_hash": prompt_hash,
            "ref_manifest_hash": ref_manifest_hash or None,
            "created_at": created_at,
            # 非契约键：保留规则级原始 gates，便于人工排查（schema 允许附加字段）
            "gates": self.gates,
        }


def _issue(code: str, severity: str, detail: str, *, rule: str = "") -> dict:
    item = {"code": code, "severity": severity, "element": "", "detail": detail,
            "rule": rule}
    return item


def evaluate_image(
    image_path: str | Path,
    *,
    prompt: str = "",
    references: dict[str, dict] | None = None,
    ocr_enabled: bool = True,
) -> QAResult:
    """对一张已落盘的分镜图跑确定性规则（IO：读文件/ffprobe/可选 OCR）。"""
    if not qa_enabled():
        return QAResult(status="skipped")

    path = str(image_path)
    result = QAResult()
    probe = rules.probe_image(path)
    gate_spec = rules.check_spec(probe, evidence_path=path)
    result.gates.append(gate_spec)
    if rules.gate_status(gate_spec) == rules.LEVEL_BLOCK or not probe.get("decodable"):
        detail = (
            "图片文件不可用（不存在/0 字节/无法解码）"
            if not probe.get("decodable")
            else f"规格不合格：{gate_spec.get('measured')}"
        )
        result.status = LEVEL_FAIL
        result.issues.append(_issue(ISSUE_OTHER, LEVEL_FAIL, detail, rule="IQ1_spec"))
        result.codes.append("IQ1_spec")
        result.retryable = False
        return result
    if rules.gate_status(gate_spec) != rules.LEVEL_OK:
        measured = gate_spec.get("measured") or {}
        th = gate_spec.get("threshold") or {}
        dims_ok = (
            int(measured.get("width") or 0) >= int(th.get("min_width") or 0)
            and int(measured.get("height") or 0) >= int(th.get("min_height") or 0)
            and bool(measured.get("aspect_ok"))
        )
        low_bytes_only = dims_ok and int(measured.get("bytes") or 0) < int(
            th.get("min_bytes") or 0)
        if low_bytes_only:
            # 纯「文件偏小」但尺寸/比例都合格的平色图不拦（W209 该阈值本就是 warn）
            result.issues.append(_issue(
                ISSUE_OTHER, LEVEL_WARN,
                f"IQ1_spec 提示：文件偏小（{measured.get('bytes')} 字节）",
                rule="IQ1_spec",
            ))
        else:
            # 分辨率/宽高比/坏文件：按任务口径判不合格并 blocked，不自动重试
            result.status = LEVEL_FAIL
            result.issues.append(_issue(
                ISSUE_OTHER, LEVEL_FAIL,
                f"规格不合格（分辨率/宽高比）：{measured}",
                rule="IQ1_spec",
            ))
            result.codes.append("IQ1_spec")
            result.retryable = False
            return result

    try:
        rgb = rules.decode_rgb24(path)
    except Exception as e:  # noqa: BLE001 - 刚判过可解码，这里失败按 unknown（不误杀）
        logger.warning("[drama.qa] 详情解码失败 %s: %s: %s", path, type(e).__name__, e)
        result.status = rules.LEVEL_UNKNOWN
        return result
    gray = rules.to_gray(rgb)
    lab = rules.srgb_to_lab(rgb)

    gate_dark = rules.check_dark_blown(gray, rgb, evidence_path=path)
    gate_blur = rules.check_blur(gray, evidence_path=path)
    gate_dup = rules.check_duplicate(
        rules.thumbnail_signature(gray), references or {}, evidence_path=path,
    )
    result.gates.extend([gate_dark, gate_blur, gate_dup])
    result.signature = rules.thumbnail_signature(gray)

    # 弱信号：只 warn，不阻断不重试
    for gate in (gate_dark, gate_blur):
        if rules.gate_status(gate) == rules.LEVEL_WARN:
            result.issues.append(_issue(
                ISSUE_OTHER, LEVEL_WARN,
                f"{gate.get('id')} 告警：{gate.get('measured')}", rule=str(gate.get("id")),
            ))

    # IQ5：只有命中才 fail（精确率 1.00），且是可重试的 fail
    if rules.gate_status(gate_dup) == rules.LEVEL_WARN:
        measured = gate_dup.get("measured") or {}
        nearest = measured.get("nearest") or {}
        result.status = LEVEL_FAIL
        result.retryable = True
        result.codes.append("IQ5_duplicate")
        result.issues.append(_issue(
            ISSUE_OTHER, LEVEL_FAIL,
            f"与其它镜画面重复（最近 {nearest.get('key')} / "
            f"hamming={nearest.get('hamming')} / mae={nearest.get('mae')}）",
            rule="IQ5_duplicate",
        ))

    # 文字字面核对：prompt 明确要求文字时才跑；OCR 不可用 → warn 降级
    literals = quoted_literals(prompt)
    if literals and ocr_enabled:
        available, scanned = ocr_text(path)
        if not available:
            result.ocr = {"available": False, "literals": literals}
            result.issues.append(_issue(
                ISSUE_OTHER, LEVEL_WARN,
                "OCR 不可用，字面文字核对跳过（未阻断、未重试）", rule="text_literal",
            ))
        else:
            expected = "".join(literals)
            coverage = round(text_coverage(expected, scanned), 3)
            result.ocr = {"available": True, "literals": literals,
                          "coverage": coverage}
            if coverage < 0.6:
                result.issues.append(_issue(
                    ISSUE_OTHER, LEVEL_WARN,
                    f"要求的文字未出现（覆盖率 {coverage:.0%} < 60%）：{expected}",
                    rule="text_literal",
                ))

    result.status = (LEVEL_FAIL
                     if any(i["severity"] == LEVEL_FAIL for i in result.issues)
                     else "pass")  # warn/无问题都算通过（warn 只留痕）
    return result


# ---------------------------------------------------------------------------
# 候选表（每次成功出图一行，按 attempt 唯一）
# ---------------------------------------------------------------------------

def candidate_path(drama_id: str, shot_id: int, attempt: int, data: bytes) -> Path:
    base = Path(settings.DATA_DIR) / "drama" / drama_id / "shots" / "candidates"
    base.mkdir(parents=True, exist_ok=True)
    return base / f"shot_{shot_id}_a{attempt}_{sha256_short(data)}.png"


async def record_candidate(
    session, *, drama_id: str, episode_id: str, shot_id: int, attempt: int,
    path: str, key: str | None, prompt_hash: str, model: str,
    qa: dict | None, status: str,
) -> int | None:
    """写一行候选；同 (shot,kind,attempt) 已存在则返回既有 id（幂等）。"""
    existing = await session.scalar(
        select(DramaShotCandidate.id).where(
            DramaShotCandidate.shot_id == int(shot_id),
            DramaShotCandidate.kind == "image",
            DramaShotCandidate.attempt == int(attempt),
        )
    )
    if existing is not None:
        return int(existing)
    row = DramaShotCandidate(
        drama_id=drama_id, episode_id=episode_id, shot_id=int(shot_id),
        kind="image", attempt=int(attempt), path=path, key=key,
        prompt_hash=prompt_hash, model=model,
        qa_json=(json.dumps(qa, ensure_ascii=False) if qa else None),
        status=status,
    )
    try:
        # 用 savepoint：并发同 attempt 撞唯一约束只回滚这一行，不连带丢弃本事务里的状态写
        async with session.begin_nested():
            session.add(row)
            await session.flush()
    except Exception as e:  # noqa: BLE001 - 唯一约束兜底，不阻断出图
        logger.info("[drama.qa] 候选写入冲突 shot=%s attempt=%s: %s",
                    shot_id, attempt, e)
        return None
    return int(row.id)


async def bump_retry_counters(session, *, shot_id: int, episode_id: str) -> dict:
    """QA fail 且决定自动重试时：单镜 +1、整集 +1（契约 §E.1，只此一处 +1）。"""
    shot = await session.get(DramaShot, int(shot_id))
    if shot is not None:
        shot.image_attempt = int(shot.image_attempt or 0) + 1
    episode = await session.get(DramaEpisode, episode_id)
    if episode is not None:
        episode.quality_retry_count = int(episode.quality_retry_count or 0) + 1
    return {
        "image_attempt": int(shot.image_attempt) if shot is not None else 0,
        "episode_quality_retry_count": (
            int(episode.quality_retry_count) if episode is not None else 0),
    }


async def references_for_shot(session, drama_id: str, shot_id: int) -> dict[str, dict]:
    """同项目其它镜的签名（排除本镜的所有历史版本）→ IQ5 的 references。"""
    rows = (await session.execute(
        select(DramaShot.id, DramaShot.image_path, DramaShot.idx).where(
            DramaShot.drama_id == drama_id,
            DramaShot.id != int(shot_id),
            DramaShot.image_path.is_not(None),
        )
    )).all()
    refs: dict[str, dict] = {}
    for sid, path, idx in rows:
        if not path:
            continue
        sig = image_signature(path)
        if sig:
            refs[f"shot{idx}#{sid}"] = sig
    return refs


async def compose_media_issues(shots, *, allow_video: bool = True) -> list[dict]:
    """合成前闸门：IQ1 规格不合格/坏文件/blocked 的镜头一律拦下（不静默丢镜）。

    `allow_video=True`（完整版）：视频可用就不看静帧；`False`（图文版）：必须静帧可用。
    """
    issues: list[dict] = []
    for shot in shots:
        if str(getattr(shot, "image_status", "") or "") == "blocked":
            issues.append({
                "shot_id": int(shot.id), "idx": getattr(shot, "idx", None),
                "reason": "image_status=blocked（质检待人工）",
            })
            continue
        video = Path(shot.video_path) if getattr(shot, "video_path", None) else None
        if allow_video and video is not None and video.is_file() and video.stat().st_size > 0:
            continue
        img = Path(shot.image_path) if getattr(shot, "image_path", None) else None
        if img is None or not img.is_file() or img.stat().st_size <= 0:
            issues.append({
                "shot_id": int(shot.id), "idx": getattr(shot, "idx", None),
                "reason": "既无可用视频、也无可用静帧（IQ1 规格不合格）",
            })
            continue
        probe = rules.probe_image(img)
        if not probe.get("decodable"):
            issues.append({
                "shot_id": int(shot.id), "idx": getattr(shot, "idx", None),
                "reason": "静帧无法解码（IQ1 规格不合格）",
            })
    return issues


async def shot_character_ids(session, drama_id: str) -> set[int]:
    """项目内的角色资产 id（用于多人同框判定）。"""
    rows = (await session.execute(
        select(DramaAsset.id).where(
            DramaAsset.drama_id == drama_id, DramaAsset.kind == "character",
        )
    )).all()
    return {int(r[0]) for r in rows}