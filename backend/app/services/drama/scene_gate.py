"""W229：分镜图生成前的「场景数据闸门」（scene gate）。

背景：提示词修不好数据错误（见 `docs/research/prompt-design-20261216/report.md` §0.3）。
78 镜剧情写「外门遴选报名台」却绑着「破屋小院」场景卡；80 镜同镜写两处空间、
还把画外角色列进参考图。这类错误改 prompt 只会「把错的内容画得更精致」，
所以付费生成之前先做一次确定性判定。

模式由 `DRAMA_SCENE_GATE_MODE` 决定，**默认 off**（灰度开关由项目负责人另行报批）。
W234 起**三种模式都做本地检测并记录**（纯本地、零成本），区别只在「是否影响流程」：

- `off`  ：检测并记录到 `drama_shots.image_qa_json.scene_gate`，完全不影响出图（默认）；
- `warn` ：检测并记录，流程与 off 相同，命中问题多打一条 warning 日志；
- `block`：L0（精确事实）阻断本镜出图，L1 仍只告警。

这样页面始终能看到「哪些镜有问题」，由人决定要不要重跑。

判定分档（与 `services/drama/precheck.py` 同口径）：
- **L0**：谓词精确、无歧义，放行就等于付钱画错 → block 模式下阻断；
- **L1**：依赖语义/命名，误报会误杀真实剧情 → 只记录，任何模式都不拦。

本模块是纯函数（只用标准库），不读写数据库、不 import ORM，便于离线测试。
"""

from __future__ import annotations

from datetime import UTC, datetime

SCENE_GATE_MODES = ("off", "warn", "block")
DEFAULT_SCENE_GATE_MODE = "off"

#: 参考图资产可用状态（与 shots._REF_OK_STATUS 同口径；draft/failed/pending 不可引用）
REF_OK_STATUS = ("ready", "imaged")

#: L1「画外表述」触发词：出现任一即认为 scene_desc 里塞了画不进画面的内容
OFFSCREEN_WORDS = (
    "画外", "另一端", "与此同时", "传音", "回忆", "闪回", "传来", "只闻其声",
)

#: 规则表：rule → (kind, 一句话说明)。写进报告与告警文案时用同一份口径。
RULES: dict[str, tuple[str, str]] = {
    "sg_scene_unbound": ("L0", "scene_asset_id 为空，分镜图没有场景锚"),
    "sg_scene_missing": ("L0", "绑定的场景资产不存在"),
    "sg_scene_not_scene": ("L0", "绑定的资产不是场景卡（kind≠scene）"),
    "sg_scene_no_image": ("L0", "场景卡没有可用（ready/imaged）的场景图"),
    "sg_multi_space": ("L0", "参考图里出现两个及以上不同场景资产（跨空间同镜）"),
    "sg_ref_bad_status": ("L0", "参考图资产状态不在 ready/imaged"),
    "sg_desc_other_scene": ("L1", "scene_desc 提到另一个已登记场景名"),
    "sg_offscreen_character": ("L1", "asset_ids 含不在本场 characters 的角色（画外角色进参考图）"),
    "sg_offscreen_words": ("L1", "scene_desc 命中画外表述（声音/回忆/另一端）"),
    "sg_ref_truncated": ("L1", "参考图超过上限被裁剪"),
}


def _issue(rule: str, msg: str) -> dict:
    kind = RULES[rule][0]
    return {"rule": rule, "kind": kind, "msg": msg}


def normalize_mode(mode: str | None) -> str:
    """把配置值收敛到 off/warn/block；未知值按 off（宁可不动流程，也不误拦）。"""
    val = str(mode or "").strip().lower()
    return val if val in SCENE_GATE_MODES else DEFAULT_SCENE_GATE_MODE


def is_known_mode(mode: str | None) -> bool:
    return str(mode or "").strip().lower() in SCENE_GATE_MODES


def evaluate(
    *,
    mode: str,
    scene_asset_id: int | None = None,
    scene_asset: dict | None = None,
    manifest: list[dict] | None = None,
    asset_ids: list[int] | None = None,
    character_names: dict[int, str] | None = None,
    scene_characters: set[int] | None = None,
    scene_desc: str = "",
    other_scene_names: list[str] | None = None,
    ref_limit: int = 4,
    truncated: bool = False,
) -> list[dict]:
    """判一次本镜的场景闸门，返回问题列表（[] = 通过）。

    W234：**任何模式都判**（off/warn/block 结果一致），mode 只由调用方决定是否阻断。
    

    参数（由 `shots.py` 从真实数据算好再传，本函数不碰库）：
    - `scene_asset`：{"id","name","kind","has_image","status"}，资产不存在时传 None；
    - `manifest`：参考图清单（`ref_manifest_json` 口径：source/asset_id/status/prompt_index）；
    - `scene_characters`：本场 `scenes_json.characters`（None = 数据不可用，跳过该条）；
    - `other_scene_names`：本项目其它已登记场景名（不含本镜绑定场景）；
    - `truncated`：参考图候选数超过上限、已被裁剪。
    """
    issues: list[dict] = []
    manifest = list(manifest or [])
    asset_ids = list(asset_ids or [])
    names = {int(k): str(v) for k, v in (character_names or {}).items()}
    other_names = [n for n in (other_scene_names or []) if str(n or "").strip()]

    # ---- L0-1 场景绑定：必须绑到一张有可用图的场景卡 -------------------------
    if not scene_asset_id:
        issues.append(_issue(
            "sg_scene_unbound",
            "本镜 scene_asset_id 为空：背景只能由模型编造，先补场景绑定再出图",
        ))
    elif scene_asset is None:
        issues.append(_issue(
            "sg_scene_missing",
            f"绑定的场景资产 id={scene_asset_id} 在资产表里不存在",
        ))
    else:
        name = str(scene_asset.get("name") or "")
        kind = str(scene_asset.get("kind") or "")
        if kind != "scene":
            issues.append(_issue(
                "sg_scene_not_scene",
                f"scene_asset_id={scene_asset_id} 指向 {kind or '未知类型'} 资产「{name}」，不是场景卡",
            ))
        elif not scene_asset.get("has_image"):
            status = str(scene_asset.get("status") or "无图")
            issues.append(_issue(
                "sg_scene_no_image",
                f"场景「{name}」没有可用场景图（当前 {status}），"
                "参考图里不会有场景锚，先出空景图或换 ready 的场景卡",
            ))

    # ---- L0-2 参考图跨空间：不同场景资产 ≥2 --------------------------------
    scene_asset_ids: list[int] = []
    for entry in manifest:
        if str(entry.get("source") or "") != "scene":
            continue
        try:
            aid = int(entry.get("asset_id"))
        except (TypeError, ValueError):
            continue
        if aid not in scene_asset_ids:
            scene_asset_ids.append(aid)
    if len(scene_asset_ids) >= 2:
        issues.append(_issue(
            "sg_multi_space",
            f"参考图里出现 {len(scene_asset_ids)} 个不同场景资产（id={scene_asset_ids}），"
            "跨空间同镜必须先拆镜",
        ))

    # ---- L0-3 参考图资产状态：不能拿 draft/failed 的图去付费出图 -------------
    bad_refs: list[str] = []
    for entry in manifest:
        if str(entry.get("source") or "") == "prev_shot":
            continue
        aid = entry.get("asset_id")
        if aid is None:
            continue
        status = str(entry.get("status") or "")
        if status and status not in REF_OK_STATUS:
            bad_refs.append(f"资产{aid}={status}")
    if bad_refs:
        issues.append(_issue(
            "sg_ref_bad_status",
            "参考图资产状态不可引用："
            + "、".join(bad_refs)
            + f"（只允许 {'/'.join(REF_OK_STATUS)}）",
        ))

    # ---- L1 只告警 ---------------------------------------------------------
    desc = str(scene_desc or "")
    if desc:
        hits = [w for w in OFFSCREEN_WORDS if w in desc]
        if hits:
            issues.append(_issue(
                "sg_offscreen_words",
                f"scene_desc 命中画外表述 {('、'.join(hits))[:60]}：这些内容画不进单帧，"
                "应改为画外音或拆镜（本镜照常出图）",
            ))
        mentioned = [n for n in other_names if len(n) >= 2 and n in desc]
        if mentioned:
            issues.append(_issue(
                "sg_desc_other_scene",
                f"scene_desc 提到另一个场景 {('、'.join(mentioned))[:80]}，"
                "与大场景绑定可能不一致（本镜照常出图）",
            ))

    if scene_characters:
        char_ids = [aid for aid in asset_ids if aid in names]
        extra = [aid for aid in char_ids if aid not in scene_characters]
        if extra:
            labels = [f"{names.get(aid) or ''}({aid})" for aid in extra]
            issues.append(_issue(
                "sg_offscreen_character",
                f"asset_ids 含不在本场 characters 的角色 {('、'.join(labels))[:100]}："
                "画外角色会被当成入画角色并入参考图（本镜照常出图）",
            ))

    if truncated or len(manifest) > int(ref_limit or 4):
        issues.append(_issue(
            "sg_ref_truncated",
            f"参考图 {len(manifest)} 张超过上限 {int(ref_limit or 4)}，多出的已裁剪"
            "（一致性可能下降）",
        ))

    return issues


def l0_issues(issues: list[dict]) -> list[dict]:
    return [i for i in (issues or []) if str(i.get("kind")) == "L0"]


def payload(mode: str, issues: list[dict], *, prompt_version: str = "",
            error: str = "") -> dict:
    """落库载荷（写进 `image_qa_json.scene_gate`，不新增表/列）。

    W234：三模式都写；`image_prompt_version` 记当时使用的模板版本，
    检测自身异常记进 `error`（有 error 时 issues 为空，不影响出图）。
    """
    items = list(issues or [])
    return {
        "mode": normalize_mode(mode),
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "issues": items,
        "l0_count": len(l0_issues(items)),
        "l1_count": len(items) - len(l0_issues(items)),
        "image_prompt_version": str(prompt_version or "") or None,
        "error": (str(error) or None),
    }


def summarize(issues: list[dict], *, limit: int = 3) -> str:
    """人读摘要（写 `drama_shots.error` 用）。"""
    items = list(issues or [])
    if not items:
        return "通过"
    head = [f"{i.get('rule')}：{i.get('msg')}" for i in items[:limit]]
    tail = f"（共 {len(items)} 条）" if len(items) > limit else ""
    return "；".join(head) + tail