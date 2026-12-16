"""资产定妆图（§8.2）：本阶段不再调用 LLM，也不再增删 `drama_assets` 行。

资产设定由 `outline` 阶段生成（§8.1.2–8.1.4）；这里只读取已有资产出定妆图。

一场一镜（scene 模式）后参考图会成为首帧的主体，因此定妆图规范整体重做：
- 出图范围：character / scene / prop 三类，`image_path` 为空的都出（道具不再跳过；
  W231 起单资产/单状态重出图接口也不再拒绝 prop）；
- 统一输出 832×1472 竖版（provider 尺寸不可控，落盘前用 ffmpeg 归一化）；
- 图面**零文字**：模板本身不再出现「设定图」字样，且 `locked_prompt` 里的角色名、
  身高体重、色板等标注会先清洗掉——图上有汉字会被视频模型当水印抄进正片；
- 三类各用一套「英文风格锁 + 中文内容 + 中英负向词」模板（实测混合版最优）。
"""
from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select

from ...core.config import settings
from ...db.models import DramaAsset, DramaAssetState, DramaEpisode, DramaProject
from ...db.session import get_session_factory
from .archive import archive_in_background, set_asset_state_key
from .usage import (
    DramaCostUnknownError,
    assert_image_cost_known,
    check_budget,
)
from .generation_accounting import next_attempt, record_media_generation
from .util import fit_image_to, stable_hash
from . import asset_states
from . import voice_casting
from .freeze import ensure_project_writable

logger = logging.getLogger(__name__)

_IMAGE_KINDS = ("character", "scene", "prop")
# 定妆图 / 参考图规范像素：竖屏短剧 832×1472（设计定稿），其余画幅按同一定义缩放
_ASSET_IMAGE_SIZE = (832, 1472)
_ASSET_IMAGE_SIZES = {
    "9:16": (832, 1472),
    "16:9": (1472, 832),
    "1:1": (1024, 1024),
}
# 历史数据里被模型脑补出来的错名（非本资产名），出图前一并剔除，避免画到图上
_STALE_NAME_TOKENS = ("林晓", "李昊")


_STYLE_LOCK = {
    "character": (
        "2D Chinese animation still frame, cel-shaded anime style, clean sharp line art, "
        "{frame_en} medium-full shot from knees up, single character standing at "
        "15-degree 3/4 angle looking forward, cinematic soft key light, "
        "dark neutral atmospheric bokeh background"
    ),
    "scene": (
        "2D Chinese animation background art, cel-shaded environment, {frame_en} "
        "wide-angle deep-perspective establishing shot, clear foreground-midground-background "
        "layers, consistent directional lighting, empty scene without people"
    ),
    "prop": (
        "2D Chinese animation prop close-up, cel-shaded object, {frame_en} frame, "
        "single isolated object centered occupying 60% of frame, 45-degree angle, rim light, "
        "dark neutral gradient background"
    ),
}

_CONTENT_TMPL = {
    "character": "单人{frame_zh}定妆剧照（膝上七分身，无其他人）：{body}。"
                 "五官轮廓、发型层次与衣领袖口腰饰材质清晰，深暗纯净柔焦环境底。",
    "scene": "竖屏纵深场景空镜（严禁出现人物）：{body}。"
             "前中远景空间纵深与地面尺度明确，主光源方向统一，满足长镜头调度。",
    "prop": "单件道具居中特写（无手部抓握）：{body}。结构比例与材质纹理清晰。",
}

_NEGATIVE_ZH = {
    "character": "禁止任何文字、汉字、姓名签、身高标注、印章水印；禁止设定图排版、"
                 "多视图、三视图、分屏网格、色板色卡、纯白背景、多人同框",
    "scene": "禁止人物、人影、人群、文字招牌、边框、四宫格、分屏拼图",
    "prop": "禁止人物、手部、尺寸标注文字、拆解线框、多角度同框、纯白底",
}

_NEGATIVE_EN = {
    "character": "no text, no character sheet, no multiple views, no split screen, "
                 "no color palette, no pure white background",
    "scene": "no people, no characters, no text, no grid, no split panels",
    "prop": "no text, no hands, no multiple angles, no diagram",
}

# 定妆图上不该出现的排版类标注（「设定图」「色板」「173cm」这类文字一旦渲染进图，
# 视频模型会当水印抄进正片）
_LAYOUT_NOISE_RE = re.compile(
    r"(设定图|分镜图|角色卡|三视图|多视图|正面图|侧面图|背面图|色板|配色板|"
    r"身高\s*\d+(\.\d+)?\s*(cm|CM|厘米)?|\d+(\.\d+)?\s*(cm|CM|厘米)|"
    r"体重\s*\d+(\.\d+)?\s*(kg|KG|公斤)?|\d+\s*岁|[一二三四五六七八九十]{1,3}岁)"
)


def sanitize_locked_prompt(text: str, name: str = "") -> str:
    """清洗参考图文字锚：去本资产名、历史错名、身高体重色板等排版标注。

    幂等：对同一文本重复调用结果不变，不需要改库，出图时统一生效。
    """
    out = str(text or "")
    for token in (name, *_STALE_NAME_TOKENS):
        token = (token or "").strip()
        if len(token) >= 2:
            out = out.replace(token, "")
    out = re.sub(r"(色板|配色板)\s*[：:][^，。；]*", "", out)
    out = _LAYOUT_NOISE_RE.sub("", out)
    out = re.sub(r"[，,；;。]\s*[：:]", "，", out)
    out = re.sub(r"[，,；;。]{2,}", "，", out)
    out = re.sub(r"\s{2,}", " ", out)
    return out.strip(" ，,；;。\t\n")


def asset_image_size(aspect_ratio: str | None) -> tuple[int, int]:
    """定妆图规范像素：竖屏 832×1472，16:9 / 1:1 按同一定义换算。"""
    return _ASSET_IMAGE_SIZES.get(str(aspect_ratio or "9:16"), _ASSET_IMAGE_SIZE)


def _frame_word(aspect_ratio: str | None) -> tuple[str, str]:
    aspect = str(aspect_ratio or "9:16")
    if aspect == "16:9":
        return "16:9 horizontal", "横版 16:9"
    if aspect == "1:1":
        return "1:1 square", "方形 1:1"
    return "9:16 vertical", "竖版 9:16"


def build_asset_prompt(
    asset: DramaAsset, project: DramaProject, *, aspect_ratio: str | None = None,
    state: "asset_states.DramaAssetState | None" = None,
) -> tuple[str, str]:
    """按资产类型拼「英文风格锁 + 中文内容 + 中英负向词」，返回 (正向, 负向)。

    英文只做风格与技术控制，中文负责内容描述；两段都进 prompt，负向词同时以
    `negative_prompt` 参数下发（Gemini 通道认该字段，OpenAI 兼容通道忽略，故也写进正向）。

    `state` 给出时按该状态版本的 `locked_prompt` 出图（W78）；为空回退资产自身的
    locked_prompt，与 W78 之前完全一致。
    """
    kind = asset.kind if asset.kind in _STYLE_LOCK else "character"
    locked = asset_states.state_prompt_text(asset, state)
    body = sanitize_locked_prompt(locked, asset.name)
    if not body:
        body = sanitize_locked_prompt(asset.name, asset.name)
    state_clause = asset_states.state_label_clause(state)
    style_hint = str(project.style or "2D国漫厚涂").strip()
    frame_en, frame_zh = _frame_word(aspect_ratio if aspect_ratio is not None
                                    else getattr(project, "aspect_ratio", None))
    prompt = (
        f"{_STYLE_LOCK[kind].format(frame_en=frame_en)}. "
        f"画风：{style_hint}，{frame_zh}。"
        + _CONTENT_TMPL[kind].format(body=body + state_clause, frame_zh=frame_zh)
        + "。"
        + _NEGATIVE_ZH[kind]
    )
    negative = f"{_NEGATIVE_ZH[kind]}。{_NEGATIVE_EN[kind]}"
    return prompt, negative


async def recommend_voice(gender: str, exclude: set[str]) -> str:
    """按性别从当前激活 TTS 音色库推荐一个音色（排除已用），不调 LLM。"""
    from ...ai.factory import get_tts

    try:
        voices = await get_tts().list_voices()
    except Exception as e:  # noqa: BLE001
        logger.warning("[drama] 音色列表获取失败: %s: %s", type(e).__name__, e)
        return ""
    want = "male" if (gender or "unknown") == "male" else "female" if gender == "female" else None
    for v in voices:
        vid = str(v.get("id") or "")
        if not vid or vid in exclude:
            continue
        if want is None or (v.get("gender") or "") == want:
            return vid
    return ""


async def _mark_asset_image_failed(asset_id: int, state_id: int | None) -> None:
    """本次出图失败/被成本预检拒绝：资产标 failed，并清掉为本次新开的空版本。

    「本次为已有图的状态新开的空版本」失败就撤掉，让当前版本回落到上一张好图
    （否则 MAX(version) 会指向一张空图）；原本就有图的版本只标 image_status=failed。
    """
    factory = get_session_factory()
    async with factory() as s:
        asset = await s.get(DramaAsset, asset_id)
        state = await s.get(DramaAssetState, state_id) if state_id else None
        # W231：只有 default 形态的失败才影响资产整体状态（分镜参考图按资产 status 判可用性）；
        # 某个非 default 状态（受伤/换装）出图失败不能把主资产标 failed，更不能动它的原图。
        is_default = state is None or state.state_key == asset_states.DEFAULT_STATE_KEY
        if state is not None:
            if (not str(state.image_path or "").strip()
                    and int(state.version or 1) > 1):
                await s.delete(state)
            else:
                state.image_status = "failed"
            await s.flush()
        if asset is not None and is_default:
            # default 形态失败：沿用 W78 契约标 failed（页面据此提示重试），
            # 但旧图行/文件不动（失败不改变原图）。非 default 状态失败不碰资产 status（W231）。
            asset.status = "failed"
        await s.commit()


async def _record_asset_image_outcome(
    drama_id: str, state_id: int, *, model: str, owner_user_id: int | None,
    attempt: int, output_ok: bool, upstream_status: str | None = None,
    terminal: bool = False, bill=None, reason: str = "",
) -> None:
    """W207：定妆图失败的兜底记账（独立 session，失败只 warning，不影响失败标记）。"""
    factory = get_session_factory()
    try:
        async with factory() as s:
            await record_media_generation(
                s, drama_id=drama_id, episode_id=None, stage="assets", model=model,
                kind="image", bill=bill, output_ok=output_ok,
                upstream_status=upstream_status, object_type="asset_state",
                object_id=str(state_id), attempt=attempt,
                owner_user_id=owner_user_id, calls=1, chars=1,
                terminal=terminal, reason=reason,
            )
            await s.commit()
    except Exception as e:  # noqa: BLE001 - 账本写失败不能掩盖真实生成结论
        logger.warning("[drama] 定妆图失败记账异常 state=%s: %s: %s",
                       state_id, type(e).__name__, e)


# ---------------------------------------------------------------------------
# W231：同一状态「在途出图」去重（防并发重复点击重复扣费）
# ---------------------------------------------------------------------------

#: 进程内在途键 `{asset_id}:{state_key}`。单进程 uvicorn 下精确生效；
#: 跨进程再看数据库（最新状态行 image_status=pending 且更新时间在宽限内）。
_RUNNING_ASSET_STATES: set[str] = set()
#: 数据库 pending 宽限（秒）：崩溃残留的 pending 行最多挡这么久，之后允许重试
_ASSET_RUNNING_GRACE_SECONDS = 600


def asset_run_key(asset_id: int, state_key: str) -> str:
    return f"{int(asset_id)}:{str(state_key or asset_states.DEFAULT_STATE_KEY)}"


def try_begin_asset_run(asset_id: int, state_key: str) -> bool:
    """登记一次在途出图；已在途返回 False（调用方按「已在进行中」返回，不再排任务）。"""
    key = asset_run_key(asset_id, state_key)
    if key in _RUNNING_ASSET_STATES:
        return False
    _RUNNING_ASSET_STATES.add(key)
    return True


def end_asset_run(asset_id: int, state_key: str) -> None:
    _RUNNING_ASSET_STATES.discard(asset_run_key(asset_id, state_key))


def asset_run_active(asset_id: int, state_key: str) -> bool:
    """该状态当前是否在本进程内出图（只读查询，供「无图但在途」的接口判定用）。"""
    return asset_run_key(asset_id, state_key) in _RUNNING_ASSET_STATES


async def asset_run_in_flight(
    s, asset_id: int, state_key: str, *,
    grace_seconds: float = _ASSET_RUNNING_GRACE_SECONDS,
) -> bool:
    """跨进程/重启后的兜底：该状态最新版还是 pending 且更新时间在宽限内 → 视为在途。"""
    from datetime import timedelta

    row = (
        await s.execute(
            select(DramaAssetState)
            .where(
                DramaAssetState.asset_id == int(asset_id),
                DramaAssetState.state_key == str(state_key),
            )
            .order_by(DramaAssetState.version.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None or str(row.image_status or "") != "pending":
        return False
    updated = getattr(row, "updated_at", None)
    if updated is None:
        return False
    try:
        return (datetime.now(UTC).replace(tzinfo=None) - updated).total_seconds() < grace_seconds
    except TypeError:  # 历史行可能是字符串
        return False


async def generate_asset_state_image_guarded(
    drama_id: str, owner_user_id: int | None, asset_id: int, project: DramaProject, *,
    state_id: int | None = None, state_key: str = "",
) -> None:
    """后台任务包装：无论成功/失败都释放「在途」标记（释放失败不能让任务结果丢失）。"""
    try:
        await generate_asset_image(
            drama_id, owner_user_id, asset_id, project, state_id=state_id,
        )
    finally:
        end_asset_run(asset_id, state_key or asset_states.DEFAULT_STATE_KEY)


async def generate_asset_image(
    drama_id: str, owner_user_id: int | None, asset_id: int, project: DramaProject,
    seed_offset: int = 0, *, state_id: int | None = None,
) -> None:
    """生成单条资产定妆图（seed 固定；重生成增 seed_offset）。character/scene/prop 三类都出。

    `state_id` 指定要出图的状态版本；省略 = 该资产的 default 当前形态（W78）。
    目标状态已有图时会先推进一个新版本（v2/v3…），图名
    `asset_{asset_id}_state_{state_id}_v{version}.png`，旧版本文件永不覆盖。
    """
    from ...ai.factory import get_image_provider
    from ...ai.image_context import media_gen_context

    factory = get_session_factory()
    async with factory() as s:
        # W246：冻结守卫（单张/单状态定妆图）
        await ensure_project_writable(s, drama_id, "资产定妆图生成")
        asset = await s.get(DramaAsset, asset_id)
        if asset is None:
            return
        await check_budget(s, drama_id)
        aspect = project.aspect_ratio or "9:16"
        state = await asset_states.state_for_image(s, asset, state_id=state_id)
        prompt, negative = build_asset_prompt(
            asset, project, aspect_ratio=aspect, state=state,
        )
        seed = stable_hash(drama_id, "asset", asset_id, state.state_key, prompt, seed_offset)
        # 先把状态版本行落盘，出图上下文与失败标记都按它定位（幂等键含版本）
        target_state_id = int(state.id)
        target_version = int(state.version or 1)
        request_key = f"asset_{asset_id}_state_{target_state_id}_v{target_version}"
        await s.commit()

    with media_gen_context(drama_id=drama_id, request_key=request_key, kind="asset"):
        image_provider = get_image_provider()
    if image_provider is None:
        raise RuntimeError("请先激活图片模型")
    # W181：出图前的成本预检（在**上游提交之前**）。单价缺失且不允许估算时直接抛，
    # 本次零上游调用、零 usage、零扣费；失败标记与生成失败走同一套清理逻辑。
    try:
        bill = assert_image_cost_known(image_provider, calls=1)
    except DramaCostUnknownError as e:
        await _mark_asset_image_failed(asset_id, target_state_id)
        raise
    image_model = getattr(image_provider, "model", "") or "image"
    provider = str(getattr(image_provider, "provider", "") or "")
    if provider == "libtv":
        # W150：与其他两个调用点统一——LibTV 定妆图也必须记积分，不能按 CNY 0.57/张
        image_model = f"libtv:{image_model}"
    async with factory() as s:
        # W207：本次是「这版状态图第几次出图」——成功/失败记账必须用同一个 attempt
        attempt = await next_attempt(
            s, drama_id=drama_id, object_type="asset_state",
            object_id=str(target_state_id), kind="image",
        )
    try:
        with media_gen_context(drama_id=drama_id, request_key=request_key, kind="asset"):
            data = await image_provider.generate(
                prompt, aspect_ratio=aspect, negative_prompt=negative,
            )
        data = fit_image_to(data, *asset_image_size(aspect))
    except Exception as e:  # noqa: BLE001
        error = f"{type(e).__name__}: {e}"
        await _mark_asset_image_failed(asset_id, target_state_id)
        # W207：上游失败也要落账（credits=0、refund 仅供对账），不允许账本 0 行
        await _record_asset_image_outcome(
            drama_id, target_state_id, model=image_model, owner_user_id=owner_user_id,
            attempt=attempt, output_ok=False, upstream_status="failed",
            terminal=False, bill=None, reason=f"定妆图生成异常：{error}",
        )
        raise RuntimeError(f"资产图生成失败：{error}") from e
    if not data:
        await _mark_asset_image_failed(asset_id, target_state_id)
        await _record_asset_image_outcome(
            drama_id, target_state_id, model=image_model, owner_user_id=owner_user_id,
            attempt=attempt, output_ok=False, upstream_status="failed",
            terminal=False, bill=None, reason="定妆图上游返回空产物（0 字节）",
        )
        raise RuntimeError("资产图生成失败：上游返回空产物")

    async with factory() as s:
        asset = await s.get(DramaAsset, asset_id)
        if asset is None:
            return
        state = await s.get(DramaAssetState, target_state_id)
        try:
            path = await _save_local_image(
                drama_id, "assets", asset_id, data,
                state_id=target_state_id, version=target_version,
            )
        except Exception as e:  # noqa: BLE001 - 落盘失败：产物已出但不可用
            await _record_asset_image_outcome(
                drama_id, target_state_id, model=image_model,
                owner_user_id=owner_user_id, attempt=attempt, output_ok=False,
                upstream_status="failed", terminal=False, bill=None,
                reason=f"定妆图产物落盘失败：{type(e).__name__}: {e}",
            )
            raise
        if state is not None:
            state.image_path = path
            state.image_seed = seed
            state.image_status = "imaged"
            # default 状态同时回写资产字段：历史读取路径（分镜/媒体接口/归档）零改动
            if state.state_key == asset_states.DEFAULT_STATE_KEY:
                asset.image_path = path
                asset.image_seed = seed
                asset.status = "imaged"
        else:  # 极老数据（无状态表）兜底
            asset.image_path = path
            asset.image_seed = seed
            asset.status = "imaged"
        # W181：bill 来自出图前的预检（同一口径、含 override 审计），此处不再重算
        try:
            await record_media_generation(
                s, drama_id=drama_id, episode_id=None, stage="assets",
                model=image_model, kind="image", bill=bill, output_ok=True,
                object_type="asset_state", object_id=str(target_state_id),
                attempt=attempt, owner_user_id=owner_user_id, calls=1, chars=1,
            )
        except Exception as e:  # noqa: BLE001 - 记账失败不得吞掉已出的图
            logger.warning("[drama] 定妆图记账失败 asset=%s: %s: %s",
                           asset_id, type(e).__name__, e)
        await s.commit()

    def _on_key(k: str) -> None:
        # 状态版本的 key 落到状态行；default 同时写资产（旧读取路径依赖它）
        return set_asset_state_key(target_state_id, k)

    archive_in_background(
        drama_id, "asset", path, filename=Path(path).name,
        on_key=_on_key,
    )


async def generate_episode_assets(
    drama_id: str, owner_user_id: int | None, episode_id: str, project: DramaProject,
) -> dict:
    """`assets` 阶段：为角色/场景/道具出定妆图（跳过已有图）+ 角色音色推荐。"""
    factory = get_session_factory()
    async with factory() as s:
        # W246：冻结守卫（批量资产出图）
        await ensure_project_writable(s, drama_id, "资产定妆图批量生成")
        rows = (await s.execute(
            select(DramaAsset).where(DramaAsset.drama_id == drama_id)
        )).scalars().all()
        await check_budget(s, drama_id)

    todo = [a for a in rows if a.kind in _IMAGE_KINDS and not a.image_path]
    if todo:
        # W181：整批预检先于任何上游提交（多张 + 单价缺失 → 拒绝，override 只放行单张）。
        # 放在循环外，失败直接让本阶段任务失败，不会「一张张试探」后花掉部分积分。
        from ...ai.factory import get_image_provider
        from ...ai.image_context import media_gen_context

        with media_gen_context(drama_id=drama_id, request_key="episode_assets_preflight",
                               kind="asset"):
            provider_obj = get_image_provider()
        if provider_obj is not None:
            assert_image_cost_known(provider_obj, calls=len(todo))
    imaged = failed = prop_imaged = 0
    for asset in todo:
        try:
            await generate_asset_image(drama_id, owner_user_id, asset.id, project)
            imaged += 1
            if asset.kind == "prop":
                prop_imaged += 1
        except Exception as e:  # noqa: BLE001
            failed += 1
            logger.warning("[drama] 资产定妆图失败 asset=%s kind=%s: %s: %s",
                           asset.id, asset.kind, type(e).__name__, e)

    # 角色音色选角（按档案画像匹配；不覆盖用户已选；旁白音色排除）
    voice_assigned = 0
    narrator_assigned = ""
    async with factory() as s:
        chars = (await s.execute(
            select(DramaAsset).where(
                DramaAsset.drama_id == drama_id, DramaAsset.kind == "character",
            )
        )).scalars().all()
        used: set[str] = {project.narrator_voice_id or ""} - {""}
        used |= {a.voice_id for a in chars if a.voice_id}
        pending = [a for a in chars if not a.voice_id]

        proj_row = await s.get(DramaProject, drama_id)
        need_narrator = bool(
            proj_row is not None and not (proj_row.narrator_voice_id or "").strip()
        )
        voices: list[dict] = []
        if pending or need_narrator:
            from ...ai.factory import get_tts
            try:
                voices = await get_tts().list_voices()
            except Exception as e:  # noqa: BLE001
                logger.warning("[drama] 音色列表获取失败，跳过选角: %s: %s",
                               type(e).__name__, e)

        if pending and voices:
            items = [voice_casting.cast_item_from_asset(a) for a in pending]
            portraits = await voice_casting.build_portraits(items)
            for a in pending:
                portrait = portraits.get(a.id)
                if portrait is None:  # LLM 缺项时兜底
                    portrait = voice_casting.portrait_from_rules(
                        voice_casting.cast_item_from_asset(a)
                    )
                res = voice_casting.cast_voice(portrait, a.gender, voices, used)
                if res.voice_id:
                    a.voice_id = res.voice_id
                    a.voice_speed = round(float(res.speed), 2)
                    a.voice_pitch = round(float(res.pitch), 1)
                    used.add(res.voice_id)
                    voice_assigned += 1

        # 旁白：项目未指定时自动挑「书卷气/沉稳」音色（不与角色重复、不覆盖已有值）
        if need_narrator and voices:
            vid = voice_casting.pick_narrator(voices, used)
            if vid and proj_row is not None:
                proj_row.narrator_voice_id = vid
                used.add(vid)
                narrator_assigned = vid
        await s.commit()

    if narrator_assigned:
        logger.info("[drama] 自动分配旁白音色 narrative_voice=%s", narrator_assigned)

    async with factory() as s:
        ep = await s.get(DramaEpisode, episode_id)
        if ep is not None:
            ep.status = "assets_ready"
            ep.error = None
            await s.commit()

    logger.info("[drama] assets 完成 drama=%s imaged=%d failed=%d voices=%d",
                drama_id[:8], imaged, failed, voice_assigned)
    return {
        "imaged": imaged, "failed": failed,
        "imaged_props": prop_imaged,
        "voice_assigned": voice_assigned,
        "narrator_assigned": narrator_assigned,
    }


async def _save_local_image(
    drama_id: str, sub: str, asset_id: int, data: bytes, *,
    state_id: int | None = None, version: int = 1,
) -> str:
    """落盘定妆图。状态版本用 `asset_{asset_id}_state_{state_id}_v{version}.png`。

    **禁止覆盖**：文件名由 (state_id, version) 决定，同状态新版本必然是另一个文件名；
    万一同名文件已存在（异常重入），退到 `_r{n}` 后缀并告警，绝不静默覆盖旧图。
    """
    from pathlib import Path

    base = Path(settings.DATA_DIR) / "drama" / drama_id / sub
    base.mkdir(parents=True, exist_ok=True)
    if state_id is None:
        name = asset_states.legacy_image_filename(asset_id)
    else:
        name = asset_states.state_image_filename(asset_id, state_id, version)
    p = base / name
    if p.exists():
        logger.warning("[drama] 定妆图目标文件已存在，改写副本避免覆盖: %s", p.name)
        stem, suffix = p.stem, p.suffix
        for i in range(1, 1000):
            cand = base / f"{stem}_r{i}{suffix}"
            if not cand.exists():
                p = cand
                break
    p.write_bytes(data)
    return str(p)
