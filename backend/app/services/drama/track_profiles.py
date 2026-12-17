"""W317：文武三轨·影子档（record_only）——数据文件加载/校验 + 确定性分类器。

设计契约：`docs/drama-quality/track-shadow-spec-20261217.md`（479 行，本模块是它的
可执行部分）。三条红线：

1. **只分类 + 只记版本**：不改镜数（`_shot_count`）、不改 `split_duration` /
   `scene_max_seconds`、不注入任何提示词（record_only 档 `inject_prompt=false`）；
2. **不用 LLM**：纯函数、确定性、可离线单测；同输入两次结果必须逐字节一致；
3. **分类异常绝不向上抛**：回退 `A/low/["fallback.error"]`，影子档不得成为新故障点。

轨道定义（scene 层，一场一镜时场即镜）：

- **A** 文戏/对峙：对话、信息交换、情绪对抗推进，无身体冲突（默认轨）；
- **B** 文转武/起势：由静转动，转折词 + 单个动作词；
- **C** 武戏/冲突爆发：身体冲突主导。**C 必须两条独立证据**（`combat>=2` 或
  `weapon>=1 且 impact>=1`）——宁可漏判 C，不可错判 C（P3 一旦按 C 上强动作参数，
  会把站桩对话改成打斗）。

数据文件 `backend/app/resources/track_profiles.json` 是**唯一权威**：词表、阈值、
规则顺序、hint 全在文件里；代码不写常量、设置页不提供轨参数（唯一设置项是
`DRAMA_TRACK_SHADOW_ENABLED` 布尔总开关）。启动时校验 R1–R11，任一失败**拒绝启动**。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_DATA_PATH = (
    Path(__file__).resolve().parents[2] / "resources" / "track_profiles.json"
)

TRACKS = ("A", "B", "C")
SCHEMA_VERSION = 1
CLASSIFIER_VERSION = "track-rules-1"
DEFAULT_TRACK = "A"
#: 影子档不许带调度参数（设计文档 §4.4-R9）
SCHEDULE_BLACKLIST = (
    "镜", "秒", "分钟", "景别", "特写", "近景", "中景", "全景", "远景",
    "推近", "拉远", "机位", "帧", "时长", "切",
)
_PROFILE_ID_RE = re.compile(r"^track-[a-z0-9-]+-\d+$")
_CONTENT_HASH_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
#: 词条：1–6 字，不含空白/标点（设计文档 §4.2）
_LEXICON_TOKEN_RE = re.compile(r"^[^\s\W]{1,6}$")


class TrackProfileError(RuntimeError):
    """数据文件校验失败（R1–R11 任一条）→ 启动拒绝。"""


# --------------------------------------------------------------------------- #
# 分类结果
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class TrackVerdict:
    """一场的轨道判定；`as_dict()` 的形状就是 `snapshot.tracks_by_scene` 的值。"""

    track: str
    confidence: str
    rule_ids: list[str]
    classifier_version: str = CLASSIFIER_VERSION

    def as_dict(self) -> dict[str, Any]:
        return {
            "track": self.track,
            "confidence": self.confidence,
            "rule_ids": list(self.rule_ids),
            "classifier_version": self.classifier_version,
        }


# --------------------------------------------------------------------------- #
# 内容哈希与版本串
# --------------------------------------------------------------------------- #
def compute_content_hash(raw: dict[str, Any]) -> str:
    """对「去掉 content_hash 后的规范化 JSON」计算 sha256（sorted keys / 不转义中文）。

    与设计文档 §4.2 一致；任何内容改动都必须重算本字段并在同一提交升 `profile_id`。
    """
    payload = {k: v for k, v in raw.items() if k != "content_hash"}
    canon = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canon.encode("utf-8")).hexdigest()


def compact_version(prompt_version: str, tier_code: str, track: str, content_hash: str) -> str:
    """`image_prompt_version` 紧凑格式（列是 String(32)，设计文档 §6.3）。

    `{PROMPT_VERSION}#{tier_code}{track}{hash8}`，写前断言 ≤32；record_only 档
    **不注入**，本单不写该列（留给 shadow 档），但格式与长度由单测锁定。
    """
    digest = content_hash.split(":", 1)[-1]
    value = f"{prompt_version}#{tier_code}{track}{digest[:8]}"
    if len(value) > 32:  # pragma: no cover - 防御：数据文件 hash 长度已被启动校验锁定
        raise TrackProfileError(f"版本串超长（{len(value)}>32）：{value}")
    return value


# --------------------------------------------------------------------------- #
# 加载与校验（R1–R11，失败拒绝启动）
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class TrackProfiles:
    """校验通过的参数集；运行期只读。"""

    raw: dict[str, Any]
    profile_id: str
    content_hash: str
    active_tier: str
    classifier: dict[str, Any]
    tiers: dict[str, Any]

    # -- 版本 ——
    @property
    def version(self) -> str:
        """落 `scenes_json.snapshot.shot_profile_version` 的真值（§4.3）。"""
        return f"{self.profile_id}#{self.content_hash[7:19]}"

    @property
    def tier(self) -> dict[str, Any]:
        return self.tiers[self.active_tier]

    @property
    def tier_code(self) -> str:
        return str(self.tier["tier_code"])

    @property
    def inject_prompt(self) -> bool:
        return bool(self.tier["inject_prompt"])

    def hint(self, track: str, model_profile_id: str = "conservative_v1") -> str:
        models = self.tier.get("models") or {}
        entry = (models.get(model_profile_id) or models.get("conservative_v1") or {})
        return str((entry.get(track) or {}).get("hint") or "")

    def label(self, track: str, model_profile_id: str = "conservative_v1") -> str:
        models = self.tier.get("models") or {}
        entry = (models.get(model_profile_id) or models.get("conservative_v1") or {})
        return str((entry.get(track) or {}).get("label") or "")

    # -- 分类 ——
    def classify(self, scene_no: str, scene_desc: str) -> TrackVerdict:
        return _classify(self.classifier, scene_no, scene_desc)

    def compact_version(self, track: str, prompt_version: str) -> str:
        return compact_version(prompt_version, self.tier_code, track, self.content_hash)


def _read_file(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise TrackProfileError(f"R1 数据文件不可读/不可解析：{path}（{type(e).__name__}: {e}）") from e
    if not isinstance(raw, dict):
        raise TrackProfileError(f"R1 数据文件顶层必须是 JSON 对象：{path}")
    return raw


def _require(cond: bool, rule: str, msg: str) -> None:
    if not cond:
        raise TrackProfileError(f"{rule} {msg}")


def validate(raw: dict[str, Any]) -> None:
    """启动校验 R1–R11（R1 的文件可读性由 `load_file` 负责）。失败抛 TrackProfileError。"""
    # R2：schema_version
    _require(raw.get("schema_version") == SCHEMA_VERSION,
             "R2", f"schema_version 必须为 {SCHEMA_VERSION}，实际 {raw.get('schema_version')!r}")
    # R3：内容哈希防手改
    expect_hash = compute_content_hash(raw)
    _require(str(raw.get("content_hash") or "") == expect_hash,
             "R3", f"content_hash 不符（文件 {str(raw.get('content_hash'))[:20]}…，应为 {expect_hash}）")
    _require(bool(_CONTENT_HASH_RE.match(expect_hash)), "R3", "content_hash 格式应为 sha256:<64 hex>")
    # R4：profile_id / active_tier
    pid = str(raw.get("profile_id") or "")
    _require(bool(_PROFILE_ID_RE.match(pid)), "R4", f"profile_id 命名不合法：{pid!r}")
    active = str(raw.get("active_tier") or "")
    _require(active in {"record_only", "shadow"}, "R4", f"active_tier 不合法：{active!r}")
    classifier = raw.get("classifier")
    _require(isinstance(classifier, dict), "R4/R7", "classifier 必须是对象")

    tiers = raw.get("tiers")
    _require(isinstance(tiers, dict), "R5/R11", "tiers 必须是对象")
    tier = tiers.get(active)
    _require(isinstance(tier, dict), "R11", f"active_tier={active} 在 tiers 中不存在")
    # R11：active_tier 的 inject_prompt 必须与档位语义一致
    if active == "record_only":
        _require(tier.get("inject_prompt") is False, "R11",
                 "record_only.inject_prompt 必须为 false")
    if active == "shadow":
        _require(tier.get("inject_prompt") is True, "R11",
                 "shadow.inject_prompt 必须为 true")

    # R5：当前 tier × 每个 model 下 A/B/C 齐全、label 非空 ≤20 字
    models = tier.get("models")
    _require(isinstance(models, dict) and bool(models), "R5", f"{active}.models 不能为空")
    for model_id, tracks in models.items():
        _require(isinstance(tracks, dict), "R5", f"{active}.models.{model_id} 必须是对象")
        _require(set(tracks) == set(TRACKS), "R5",
                 f"{active}.models.{model_id} 必须恰有 A/B/C，实际 {sorted(tracks)}")
        for track, entry in tracks.items():
            _require(isinstance(entry, dict), "R5", f"{active}.models.{model_id}.{track} 必须是对象")
            label = str(entry.get("label") or "")
            _require(bool(label.strip()) and len(label) <= 20, "R5",
                     f"{active}.models.{model_id}.{track}.label 必须非空且 ≤20 字：{label!r}")

    # R6：shadow.models 的 key 集合 == model_capabilities.REGISTRY 的 profile_id 集合
    shadow = tiers.get("shadow")
    _require(isinstance(shadow, dict) and isinstance(shadow.get("models"), dict),
             "R6", "tiers.shadow.models 缺失")
    from .model_capabilities import REGISTRY

    registry_ids = {str(x.profile_id) for x in REGISTRY}
    _require(set(shadow["models"]) == registry_ids, "R6",
             f"shadow.models 必须覆盖 REGISTRY {sorted(registry_ids)}，实际 {sorted(shadow['models'])}")
    # 每个档位都要按下 h 档同样覆盖（active tier 也要求全模型，避免切换档位才发现缺条目）
    for tier_name, tier_data in tiers.items():
        if not isinstance(tier_data, dict):
            continue
        _require(isinstance(tier_data.get("models"), dict), "R6",
                 f"tiers.{tier_name}.models 缺失")
        _require(set(tier_data["models"]) == registry_ids, "R6",
                 f"tiers.{tier_name}.models 必须覆盖 REGISTRY {sorted(registry_ids)}")

    # R7：分类器版本、默认轨、阈值、词表、规则
    _require(str(classifier.get("version") or "") == CLASSIFIER_VERSION, "R7",
             f"classifier.version 必须为 {CLASSIFIER_VERSION}")
    _require(str(classifier.get("default_track") or "") == DEFAULT_TRACK, "R7",
             "classifier.default_track 必须为 A（P2 契约）")
    min_chars = classifier.get("min_desc_chars")
    _require(isinstance(min_chars, int) and min_chars >= 0, "R7",
             f"min_desc_chars 必须是 ≥0 整数：{min_chars!r}")
    lexicon = classifier.get("lexicon")
    _require(isinstance(lexicon, dict) and bool(lexicon), "R7", "classifier.lexicon 不能为空")
    for signal, tokens in lexicon.items():
        _require(isinstance(tokens, list) and bool(tokens), "R7", f"lexicon.{signal} 必须是非空数组")
        _require(len(tokens) == len(set(tokens)), "R7", f"lexicon.{signal} 有重复词条")
        for token in tokens:
            _require(isinstance(token, str) and bool(_LEXICON_TOKEN_RE.match(token)), "R7",
                     f"lexicon.{signal} 词条必须是 1–6 字且无空白/标点：{token!r}")
    rules = classifier.get("rules")
    _require(isinstance(rules, list) and bool(rules), "R7", "classifier.rules 不能为空")
    seen_ids: set[str] = set()
    for pos, rule in enumerate(rules, 1):
        _require(isinstance(rule, dict), "R7", f"rules[{pos}] 必须是对象")
        rule_id = str(rule.get("id") or "")
        _require(bool(rule_id) and rule_id not in seen_ids, "R7", f"规则 id 缺失或重复：{rule_id!r}")
        seen_ids.add(rule_id)
        _require(rule.get("order") == pos, "R7", f"规则 order 必须连续：{rule_id} 期望 {pos}，实际 {rule.get('order')!r}")
        _require(str(rule.get("track") or "") in TRACKS, "R7", f"规则 {rule_id} 的 track 不合法")
        _require(str(rule.get("confidence") or "") in {"high", "low"}, "R7",
                 f"规则 {rule_id} 的 confidence 只能是 high/low")
        when = rule.get("when")
        _require(isinstance(when, dict), "R7", f"规则 {rule_id} 的 when 必须是对象")
        for key, value in when.items():
            m = re.match(r"^([a-z_]+)_(min|max)$", str(key))
            _require(bool(m), "R7", f"规则 {rule_id} 的 when 键不合法：{key!r}")
            _require(m.group(1) in lexicon, "R7",
                     f"规则 {rule_id} 的 when 信号不在 lexicon：{m.group(1)!r}")
            _require(isinstance(value, int) and not isinstance(value, bool) and value >= 0, "R7",
                     f"规则 {rule_id} 的 when.{key} 必须是 ≥0 整数：{value!r}")

    # R8：档位语义自洽 + record_only 不许有 hint
    ro = tiers.get("record_only")
    _require(isinstance(ro, dict), "R8", "tiers.record_only 缺失")
    _require(ro.get("inject_prompt") is False, "R8", "record_only.inject_prompt 必须为 false")
    _require(shadow.get("inject_prompt") is True, "R8", "shadow.inject_prompt 必须为 true")
    for model_id, tracks in (ro.get("models") or {}).items():
        for track, entry in tracks.items():
            _require(str((entry or {}).get("hint") or "") == "", "R8",
                     f"record_only.models.{model_id}.{track}.hint 必须为空串（不注入）")

    # R9：hint 不许含调度黑名单词
    for tier_name in ("record_only", "shadow"):
        for model_id, tracks in ((tiers.get(tier_name) or {}).get("models") or {}).items():
            for track, entry in (tracks or {}).items():
                hint = str((entry or {}).get("hint") or "")
                _require("\n" not in hint and "{" not in hint and "}" not in hint, "R9",
                         f"{tier_name}.{model_id}.{track}.hint 必须是单行且不含 {{}}")
                _require(len(hint) <= 60, "R9",
                         f"{tier_name}.{model_id}.{track}.hint 必须 ≤60 字")
                bad = [w for w in SCHEDULE_BLACKLIST if w in hint]
                _require(not bad, "R9",
                         f"{tier_name}.{model_id}.{track}.hint 含调度词 {bad}（影子档不许带调度参数）")

    # R10：P2 硬护栏——enforced / params 必须为 null
    reserved = raw.get("reserved")
    _require(isinstance(reserved, dict), "R10", "reserved 必须是对象")
    _require(reserved.get("enforced") is None, "R10", "reserved.enforced 必须为 null（P2 护栏）")
    _require(reserved.get("params") is None, "R10", "reserved.params 必须为 null（P2 护栏）")

    # R11 的 tier_code：单字符且全局唯一（§4.2）
    codes: list[str] = []
    for tier_name, tier_data in tiers.items():
        code = str((tier_data or {}).get("tier_code") or "")
        _require(len(code) == 1, "R11", f"tiers.{tier_name}.tier_code 必须是单字符：{code!r}")
        codes.append(code)
    _require(len(codes) == len(set(codes)), "R11", f"tier_code 必须全局唯一：{codes}")


def load_file(path: str | Path = _DATA_PATH) -> TrackProfiles:
    """读取 + 校验数据文件；失败抛 TrackProfileError（调用方在启动期应直接 raise）。"""
    raw = _read_file(Path(path))
    validate(raw)
    return TrackProfiles(
        raw=raw,
        profile_id=str(raw["profile_id"]),
        content_hash=str(raw["content_hash"]),
        active_tier=str(raw["active_tier"]),
        classifier=dict(raw["classifier"]),
        tiers=dict(raw["tiers"]),
    )


@lru_cache(maxsize=1)
def load() -> TrackProfiles:
    """进程内只加载/校验一次（启动期显式调用；`force=True` 清缓存重读）。"""
    return load_file(_DATA_PATH)


def load_cached(force: bool = False) -> TrackProfiles:
    if force:
        load.cache_clear()
    return load()


# --------------------------------------------------------------------------- #
# 分类器（确定性规则，唯一入口）
# --------------------------------------------------------------------------- #
def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", str(text or "")).strip()


def _classify(classifier: dict[str, Any], scene_no: str, scene_desc: str) -> TrackVerdict:
    """纯函数分类；任何异常回退 A/low/fallback.error（绝不向上抛）。

    `scene_no` 只用于记录/关联，**不参与判定**。
    """
    try:
        version = str(classifier.get("version") or CLASSIFIER_VERSION)
        text = _normalize(scene_desc)
        min_chars = int(classifier.get("min_desc_chars") or 0)
        if len(text) < min_chars:
            return TrackVerdict(DEFAULT_TRACK, "low", ["fallback.empty"], version)
        lexicon = classifier.get("lexicon") or {}
        counts: dict[str, int] = {}
        for signal, tokens in lexicon.items():
            # 每个词条至多计一次（去重后的命中词条数），不做子串叠加膨胀
            counts[signal] = sum(1 for token in tokens if token and token in text)
        for rule in classifier.get("rules") or []:
            when = rule.get("when") or {}
            ok = True
            for key, value in when.items():
                m = re.match(r"^([a-z_]+)_(min|max)$", str(key))
                if not m:
                    ok = False
                    break
                count = counts.get(m.group(1), 0)
                if m.group(2) == "min" and count < int(value):
                    ok = False
                if m.group(2) == "max" and count > int(value):
                    ok = False
                if not ok:
                    break
            if ok:
                return TrackVerdict(
                    str(rule.get("track") or DEFAULT_TRACK),
                    str(rule.get("confidence") or "low"),
                    [str(rule.get("id") or "")],
                    version,
                )
        return TrackVerdict(DEFAULT_TRACK, "low", ["fallback.none"], version)
    except Exception as e:  # noqa: BLE001 - 影子档不得成为新故障点
        logger.warning("[drama] 轨道分类异常（回退 A/low）：%s: %s", type(e).__name__, e)
        return TrackVerdict(DEFAULT_TRACK, "low", ["fallback.error"])


def classify_track(scene_no: str, scene_desc: str) -> TrackVerdict:
    """`classify_track(scene_no, scene_desc) -> TrackVerdict`（P3 可直接依赖的签名）。"""
    return load().classify(scene_no, scene_desc)


def tracks_for_scenes(scenes: list[Any]) -> dict[str, dict[str, Any]]:
    """把 SceneBlock 列表转成 `snapshot.tracks_by_scene`（按 `scene_no` 一一对应）。

    单场失败不影响其它场：逐场调用已内置回退，这里只防御缺字段的脏输入。
    """
    result: dict[str, dict[str, Any]] = {}
    for block in scenes or []:
        try:
            scene_no = str(getattr(block, "scene_no", "") or "")
            if not scene_no:
                continue
            content = str(getattr(block, "content", "") or "")
            result[scene_no] = classify_track(scene_no, content).as_dict()
        except Exception as e:  # noqa: BLE001
            logger.warning("[drama] 轨道分类跳过异常场：%s: %s", type(e).__name__, e)
            continue
    return result