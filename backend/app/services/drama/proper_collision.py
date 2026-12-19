"""W375：漫剧专名查重闸门（出图之前，两层）。

目标：在**付费出图之前**拦住与已存在作品撞名字的专名（角色名 / 组织宗派名 /
场景名 / 功法名 / 道具名 / 称号）。此前只有**作品标题**有同名硬信号
（`inspiration.originality.title_collision_kind`），角色名等「同一项目内各自唯一、
跨作品全无查重」。

两层（都确定性、文本阶段、不碰媒体）：

1. **本地查重（零成本，`local_collisions`）**：本项目 outline/assets 的专名与
   **库内其它项目**（assets 名 + outline 抽出的组织/功法名）、以及
   `inspiration_items` 的专名做归一化比对（归一化复用 `title_collision` 那套
   `title_key`：去空白标点/书名号/括号注记）。完全同名 → **warning**（`warnings_json`，
   不拦）；同时在 `outline` 生成提示词里注入「**已用名清单**」禁止重名。
2. **检索查重（复用 originality 的搜索通道，`search_candidates`）**：把专名打包成
   少量精确查询（如 `"林晚" 小说 角色`、`"沈氏集团" 公司`），候选的标题/摘要做
   **逐字引用校验**（quote 必须逐字出现在候选标题/摘要里，防模型编造）。判定表：
   - 单个人名命中 → **review / medium**（人名常见，不一撞就拦）；
   - 虚构专名（宗派/功法/道具/称号）完全同名 → **review / medium**；
   - 同一项目 **≥2 个专名命中同一作品** → **blocked / high**；
   - 检索失败 / 候选不足 → **unknown**（不放行、也不误判成撞名）。

结构化输出写进**追加式**检查记录表 `drama_proper_check`（只 INSERT，不 UPDATE/DELETE；
最新一条 = `ORDER BY id DESC`）：每条命中/告警都带 `proper_collision: true` /
`collision_kind`（`exact`）/ `matched_title`（被撞作品名）；**不把命中塞进 `error` 字符串**
（`error` 只放检索失败/候选不足的原因）。

防误杀（`tests/test_drama_w375_proper_collision.py` 锁定）：
- 泛词/泛称不算专名（「便利店」「办公室」「沈父」「陈姐」「周助理」等）——不进查重、
  不进「已用名清单」；
- 2 字人名是弱信号：命中需**标题命中**或**摘要里 ≥2 次**且后接虚词/标点（避免
  「林晚晴」被当成「林晚」），且**永远不单独把结论顶到 blocked**。

入口建议（报告详述）：`assets`（定妆图）与 `shots`（分镜图）阶段开头、
`pipeline.run_stage` 内、第一次付费出图之前调用 `ensure_proper_gate`；
`mode ∈ off|warn|block` 由 `settings.DRAMA_PROPER_GATE_MODE` 控制。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from ...core.config import settings
from .util import jload

logger = logging.getLogger(__name__)

#: 判定器版本（证据表 prompt_version）
PROMPT_VERSION = "proper-v1"
#: 复用窗口（小时）：名称未变且 24 小时内已有可用结论 → 不再发检索。
REUSE_HOURS = 24
#: 检索候选不足（与 originality MATCH 的 MIN_USABLE_CANDIDATES 同口径）
MIN_SEARCH_CANDIDATES = 3
#: 一次检索查重最多发几条查询 / 每条查询打包几个专名。
#: 实测（生产项目）：4 个名字塞进一条查询会显著丢召回（单名查询能命中的作品，
#: 打包查询搜不到）；所以默认一条查询一个名字（「少量精确查询」= 只查 distinctive 专名）。
MAX_QUERIES = 8
NAMES_PER_QUERY = 1
#: 「已用名清单」注入提示词时的上限（只列最相关的）
USED_NAMES_PROMPT_LIMIT = 120

MODE_OFF = "off"
MODE_WARN = "warn"
MODE_BLOCK = "block"
PROPER_GATE_MODES = (MODE_OFF, MODE_WARN, MODE_BLOCK)

STATUS_PASSED = "passed"
STATUS_REVIEW = "review"
STATUS_BLOCKED = "blocked"
STATUS_UNKNOWN = "unknown"


# ---------------------------------------------------------------------------
# 专名归类（泛词 / 泛称 / 真专名）
# ---------------------------------------------------------------------------

#: 纯泛词（场景/道具/角色）：不算专名
GENERIC_WORDS = frozenset({
    "便利店", "超市", "公司", "集团", "办公室", "顶层办公室", "出租屋", "公寓",
    "客厅", "卧室", "厨房", "天台", "巷口", "街道", "小区", "老宅", "茶室", "夜市",
    "酒店", "咖啡厅", "餐厅", "酒吧", "商场", "公园", "车站", "机场", "码头",
    "仓库", "工厂", "大厦", "广场", "走廊", "楼梯间", "学校", "医院", "教室",
    "宿舍", "医院", "公司大楼", "父亲", "母亲", "爸爸", "妈妈", "女孩", "男孩",
    "男人", "女人", "老人", "少年", "少女", "店员", "路人", "警察", "医生",
    "律师", "助理", "秘书", "司机", "老板", "总裁", "董事长", "经理", "老师",
    "学生", "朋友", "闺蜜", "同事", "邻居", "对门", "老家", "出租房", "婚房",
    "办公室", "会议室", "洗手间", "阳台", "车库", "地下车库", "天台",
})

#: 场景名里可以剥掉的「地点/场景泛称头」
PLACE_HEADS = (
    "顶层办公室", "办公室", "会议室", "便利店", "出租屋", "出租房", "茶室", "老宅",
    "天台", "巷口", "小区", "街道", "公寓", "客厅", "卧室", "厨房", "酒店", "咖啡厅",
    "餐厅", "酒吧", "商场", "公园", "车站", "机场", "码头", "仓库", "工厂", "大厦",
    "广场", "走廊", "楼梯间", "学校", "医院", "教室", "宿舍", "阳台", "车库",
)
#: 场景/道具名里可以剥掉的泛称修饰
GENERIC_MODIFIERS = (
    "深夜", "凌晨", "清晨", "傍晚", "夜晚", "白天", "旧城区", "老城区", "新城区",
    "城郊", "郊区", "市中心", "顶层", "地下", "老旧", "破旧", "繁华", "热闹",
    "安静", "空荡", "昏暗", "明亮", "偏僻", "郊区", "都市", "现代",
)
#: 数字/量词开头的泛修饰（「第三层」「二楼」）
_NUM_PREFIX_RE = re.compile(r"^(第?[一二三四五六七八九十百千万0-9]+(?:\s*[层楼区号街巷米秒天年]))")

#: 人物泛称后缀（X姐 / X哥 / X父 / X总 / X助理…）——称呼不是专名
APPELLATION_SUFFIX = (
    "助理", "秘书", "经理", "老板", "总裁", "董事长", "总监", "主管", "主任",
    "医生", "律师", "老师", "教授", "先生", "女士", "小姐", "同学", "师傅",
    "队长", "局长", "部长", "校长", "掌柜", "司机", "店员", "大爷", "大妈",
    "姐", "哥", "叔", "姨", "婶", "伯", "爷", "奶", "父", "母", "总", "董",
)
#: 道具泛称（描述性道具名不算专名）
PROP_GENERIC_HEADS = (
    "黑卡", "热牛奶", "旧怀表", "怀表", "账本", "铁盒", "相机", "胶片相机",
    "发夹", "手机", "钥匙", "钱包", "戒指", "项链", "手表", "雨伞", "背包",
    "笔记本", "信件", "照片", "茶杯", "酒杯", "牛奶", "咖啡", "便当",
)
PROP_GENERIC_MODIFIERS = (
    "银色", "金色", "黑色", "白色", "红色", "蓝色", "旧", "新", "破", "小", "大",
    "对折", "被折成两半的", "被折成两半", "父亲的", "母亲的", "祖母的", "爷爷的",
    "便利店", "旧城区", "深夜", "老", "胶片", "旧", "新", "破", "小", "大",
)

#: 组织/宗派/公司后缀（只留不易与普通词冲突的多字后缀或强后缀）
ORG_SUFFIXES = (
    "集团", "公司", "世家", "家族", "宗门", "商行", "商会", "公会", "协会",
    "学会", "学院", "书院", "学府", "委员会", "兵团", "军团", "宗", "派",
    "帮", "教", "盟", "阁", "殿", "宫", "院", "府",
)
#: 功法/招式/秘籍后缀（只留多字强后缀，避免「功」「术」「经」把普通词当名字）
SKILL_SUFFIXES = (
    "功法", "心法", "心经", "神功", "秘籍", "秘术", "神通", "大法", "真经",
    "宝典", "剑法", "刀法", "拳法", "掌法", "身法", "步法", "诀",
)
#: 称号后缀
TITLE_SUFFIXES = (
    "真人", "上仙", "仙尊", "魔尊", "剑仙", "剑圣", "丹圣", "药王", "鬼王",
    "大圣", "战神", "尊者", "老祖", "帝尊", "天王", "圣主",
)
#: 这些字符出现在后缀前时不把整段当名字（「最有权势的集团」「被宗门」这类误抽）
_NAME_STOP_CHARS = frozenset(
    "的了是在就都也又还很最更而却但其该将这给从把被让向对和与跟以为所之而且或"
    "个位名家里群批些种条件次座栋间张条段份套台车辆只支块些几多少没有不"
    "全城整个所有每个某各另别任何谁什怎么吗呢吧啊呀哦嗯"
    "却但仍又也更还只才便已曾正刚猛突轻悄连赶快先再总常"
    "说笑看听走站戴攥蹲问答喊叫哭笑想觉知道来去上下进出回开合拿放递接摸望盯转"
    "拜入到往朝冲退坐躺靠倚穿带举抬低摇点转迎送打杀救护守追逃躲藏"
    "需得要能可必顺让叫使令去出来过着地得向往往自于跟及给为以因由比像如若"
    "虽即便才颇甚极越再又已曾正刚提拉推跑做搞弄装开关拍摄录播听念读写画唱"
    "场个件种份套段条张把块只支台车辆本页句字词音声光影色味"
    "掌控握持执守管归为变叫称号名做弄搞装成存废除灭杀斩摧毁破攻防守"
    "找寻找得获拿取交还送收买卖借欠赔赚花省记忘信怕恨爱笑哭喊问讲谈听写读唱画拍摄录"
    "指摇转抬举低放拉推提压按踩踢跳跑坐躺睡醒吃渴穿脱洗烧煮切削修造种养喂骑驾飞游漂"
)
_BOOKMARK_RE = re.compile(r"[《「『“]([\u4e00-\u9fff·A-Za-z0-9]{2,10})[》」』”]")
#: identity 开头的名字（「陈默，30 岁…」「沈砚，沈家公子…」）
_LEADING_NAME_RE = re.compile(r"^\s*([\u4e00-\u9fff]{2,4})[，,、。：:\s]")
#: 「…少年张羽」「…销冠林晚蹲」这类带身份前缀的名字（非贪婪，2 字优先）
_ROLE_NAME_RE = re.compile(
    r"(?:少年|少女|青年|女孩|男孩|学生|弟子|修士|主角|女主|男主|销冠|顶流|"
    r"天才|新人|配音师|店主|店员|继承人|总裁|千金|孤儿|老兵|新兵)"
    r"([\u4e00-\u9fff]{2,3}?)(?=[，,。、；：\s的蹲说笑看听走站戴攥不也是在有])"
)


def _extract_suffixed(text: str, suffixes: tuple[str, ...], kind: str,
                      *, min_stem: int = 2, max_stem: int = 4) -> list[tuple[str, str]]:
    """按后缀模式抽名字：只看后缀前**紧邻的一段**（停用字截断），2–4 字词干。"""
    out: list[tuple[str, str]] = []
    if not text:
        return out
    for suf in sorted(suffixes, key=len, reverse=True):
        start = 0
        while True:
            idx = text.find(suf, start)
            if idx < 0:
                break
            start = idx + 1
            # 取后缀前最多 max_stem 个连续汉字
            j = idx - 1
            stem_chars: list[str] = []
            while j >= 0 and len(stem_chars) < max_stem and "\u4e00" <= text[j] <= "\u9fff":
                stem_chars.append(text[j])
                j -= 1
            stem = "".join(reversed(stem_chars))
            # 用停用字/虚词切掉前面粘连的部分，只留最后一段
            parts = re.split("[" + "".join(sorted(_NAME_STOP_CHARS)) + "]", stem)
            stem = parts[-1] if parts else ""
            if len(stem) > max_stem:
                stem = stem[-max_stem:]
            if len(stem) < min_stem:
                continue
            out.append((stem + suf, kind))
    return out


#: 明显不是人名的「角色/身份前缀 + 2 字」误抽（「少年脸上」「女主身份」这类）
_PERSON_NAME_BLACKLIST = frozenset({
    "脸上", "眼里", "眼中", "心里", "心中", "手里", "手中", "身上", "身后", "身前",
    "头上", "头顶", "脚下", "门外", "门内", "窗外", "屋里", "身上", "面前", "眼前",
    "闭嘴", "身份", "画面", "规则", "眼睛", "声音", "样子", "事情", "地方", "时候",
    "问题", "办法", "机会", "眼神", "脸色", "口气", "语气", "脑子", "脑子", "体内",
    "体内", "本源", "丹田", "魂魄", "修为", "境界", "功力", "法力", "灵根", "剑骨",
    "天赋", "记忆", "能力", "真相", "秘密", "计划", "目标", "线索", "证据", "答案",
})


def proper_mode() -> str:
    """闸门模式：off/warn/block（未知值按 warn，宁可不拦也不误拦）。"""
    raw = str(getattr(settings, "DRAMA_PROPER_GATE_MODE", MODE_BLOCK) or "").strip().lower()
    return raw if raw in PROPER_GATE_MODES else MODE_WARN


def proper_key(name: Any) -> str:
    """专名归一化：**复用 title_collision 那套**（`title_key`：去空白标点/书名号/
    平台后缀/括号注记，再小写）。"""
    from ..inspiration.originality import title_key

    return title_key(name)


def _strip_generic_tail(key: str, heads: tuple[str, ...]) -> str:
    rest = key
    for _ in range(8):
        changed = False
        for head in sorted(heads, key=len, reverse=True):
            if rest.endswith(head) and len(rest) >= len(head):
                rest = rest[: -len(head)]
                changed = True
                break
        if not changed:
            break
    return rest


def _is_appellation(key: str) -> bool:
    if key in GENERIC_WORDS:
        return True
    for suf in sorted(APPELLATION_SUFFIX, key=len, reverse=True):
        if key.endswith(suf) and len(key) > len(suf):
            return True
    return False


def name_kind_label(kind: str) -> str:
    return {
        "character": "角色", "scene": "场景", "prop": "道具", "org": "组织",
        "skill": "功法", "title": "称号",
    }.get(str(kind or ""), "专名")


def query_hint_of(kind: str) -> str:
    return {
        "character": "角色", "scene": "场景", "prop": "道具", "org": "公司",
        "skill": "功法", "title": "称号",
    }.get(str(kind or ""), "专名")


def classify_name(name: Any, kind: str, *, char_keys: set[str] | None = None) -> dict:
    """判定一个名字是不是「真专名」。

    返回 `{"name","key","kind","distinctive","reason"}`：
    - `distinctive=False`：泛词/泛称/纯描述性名字——**不查重、不进已用名清单**；
    - 场景/道具只要含**本项目角色名**或**组织/功法等强专名**就当锚点算专名。
    """
    raw = str(name or "").strip()
    key = proper_key(raw)
    chars = char_keys or set()
    out = {"name": raw, "key": key, "kind": kind, "distinctive": False, "reason": ""}
    if len(key) < 2:
        out["reason"] = "过短"
        return out
    if key in GENERIC_WORDS:
        out["reason"] = "泛词"
        return out
    if kind == "character":
        if _is_appellation(key):
            out["reason"] = "泛称（称呼不是专名）"
            return out
        out["distinctive"] = True
        return out
    if any(c and len(c) >= 2 and c in key for c in chars):
        out["distinctive"] = True
        out["reason"] = "含角色名锚点"
        return out
    if kind == "scene":
        rest = _strip_generic_tail(key, PLACE_HEADS)
        for mod in sorted(GENERIC_MODIFIERS, key=len, reverse=True):
            if rest == mod:
                rest = ""
                break
            if rest.startswith(mod) and len(rest) > len(mod):
                continue  # 前缀泛修饰保留，交给后面判断
        while rest and any(rest.startswith(m) for m in GENERIC_MODIFIERS):
            m = next(x for x in GENERIC_MODIFIERS if rest.startswith(x))
            if len(rest) == len(m):
                rest = ""
            else:
                rest = rest[len(m):]
        rest = _NUM_PREFIX_RE.sub("", rest)
        if not rest or rest in GENERIC_WORDS or _is_appellation(rest):
            out["reason"] = "泛称场景名（地点泛词+泛修饰）"
            return out
        if rest in ("沈家", "李家", "林家", "王家", "张家", "赵家", "周家", "苏家",
                    "陈家", "刘家", "杨家", "黄家", "吴家", "徐家", "孙家", "胡家") \
                or (len(rest) == 2 and rest.endswith(("氏", "家"))):
            out["reason"] = "泛称（姓氏+家/氏）"
            return out
        out["distinctive"] = True
        out["reason"] = "含实义名"
        return out
    if kind == "prop":
        rest = _strip_generic_tail(key, PROP_GENERIC_HEADS)
        while rest and any(rest.startswith(m) for m in PROP_GENERIC_MODIFIERS):
            m = next(x for x in PROP_GENERIC_MODIFIERS if rest.startswith(x))
            rest = rest[len(m):] if len(rest) > len(m) else ""
        rest = _NUM_PREFIX_RE.sub("", rest)
        # 「旧铁盒与父亲账本」这类描述性组合：把连接词/泛词全剥掉
        for sep in ("与", "和", "的", "之"):
            rest = rest.replace(sep, "")
        for head in PROP_GENERIC_HEADS:
            rest = rest.replace(head, "")
        for mod in PROP_GENERIC_MODIFIERS:
            rest = rest.replace(mod, "")
        if not rest or rest in GENERIC_WORDS or len(rest) < 2:
            out["reason"] = "描述性道具名（泛称）"
            return out
        out["distinctive"] = True
        out["reason"] = "含实义名"
        return out
    # org / skill / title：抽取器已经按后缀抽出来，做泛词兜底
    if key in GENERIC_WORDS:
        out["reason"] = "泛词"
        return out
    out["distinctive"] = True
    return out


def extract_names_from_text(text: Any, *, source: str = "text",
                            quoted: bool = True) -> list[dict]:
    """从设定文本里**确定性**抽组织/宗派/功法/称号名（不调模型）。

    只认三类证据：① 后缀模式（集团/宗/派/诀/功法/真人…）；② 书名号/引号里的名字；
    ③ 带身份前缀的名字（「少年张羽」）与 identity 开头的名字。抽出来的还要过
    `classify_name`（泛词/泛称/过短会被剔掉）。
    """
    raw = str(text or "")
    if not raw.strip():
        return []
    found: list[tuple[str, str]] = []

    def _add(name: str, kind: str) -> None:
        name = name.strip()
        if 2 <= len(proper_key(name)) <= 12:
            found.append((name, kind))

    for name, kind in _extract_suffixed(raw, ORG_SUFFIXES, "org"):
        _add(name, kind)
    for name, kind in _extract_suffixed(raw, SKILL_SUFFIXES, "skill"):
        _add(name, kind)
    for name, kind in _extract_suffixed(raw, TITLE_SUFFIXES, "title", min_stem=1):
        _add(name, kind)
    if quoted:
        for m in _BOOKMARK_RE.finditer(raw):
            name = m.group(1)
            # 引号里的普通短语（“结构优化”“垃圾”）不算名字：必须含专名后缀
            if any(name.endswith(x) for x in ORG_SUFFIXES + SKILL_SUFFIXES + TITLE_SUFFIXES):
                _add(name, "skill")

    out: list[dict] = []
    seen: set[str] = set()
    for name, kind in found:
        key = proper_key(name)
        if not key or key in seen:
            continue
        # 去掉后缀前夹着虚词/停用字的误抽（「最有权势的集团」这类）
        if any(ch in _NAME_STOP_CHARS for ch in key) and kind in ("org", "skill", "title"):
            # 允许「X氏集团」这种带「氏」的，其它停用字一律视为误抽
            if not (kind == "org" and key.endswith(("集团", "公司")) and "氏" in key):
                continue
        cls = classify_name(name, kind)
        if not cls["distinctive"]:
            continue
        seen.add(key)
        out.append({**cls, "source": source})
    return out


def _asset_value(asset: Any, key: str, default: Any = None) -> Any:
    if isinstance(asset, dict):
        return asset.get(key, default)
    return getattr(asset, key, default)


def collect_project_names(assets: list[Any] | None, outline: dict | None,
                          *, source: str = "project") -> list[dict]:
    """本项目全部专名：assets 名（character/scene/prop）+ outline 文本抽出的
    组织/功法/称号名。返回按 `proper_key` 去重后的结构化清单。"""
    chrome: list[str] = []
    for a in assets or []:
        kind = str(_asset_value(a, "kind", "") or "")
        if kind == "character":
            chrome.append(proper_key(_asset_value(a, "name", "")))
    char_keys = {k for k in chrome if k}

    out: list[dict] = []
    seen: set[str] = set()
    for a in assets or []:
        kind = str(_asset_value(a, "kind", "") or "")
        if kind not in ("character", "scene", "prop"):
            continue
        name = str(_asset_value(a, "name", "") or "")
        cls = classify_name(name, kind, char_keys=char_keys)
        if not cls["key"] or cls["key"] in seen:
            continue
        seen.add(cls["key"])
        out.append({**cls, "source": f"asset:{kind}:{_asset_value(a, 'id', '')}"})
        # 场景/道具名里含组织名（如「沈氏集团顶层办公室」）→ 额外抽出组织专名
        for extra in extract_names_from_text(name, source=f"asset_name:{kind}"):
            if extra["key"] not in seen:
                seen.add(extra["key"])
                out.append(extra)
    # outline 文本
    if isinstance(outline, dict):
        parts: list[str] = []
        for field_name in ("synopsis", "selling_points", "protagonist",
                           "antagonist_force", "genre_taste", "prototype"):
            val = outline.get(field_name)
            if isinstance(val, list):
                parts.extend(str(x) for x in val)
            elif val:
                parts.append(str(val))
        for extra in extract_names_from_text("\n".join(parts), source="outline"):
            if extra["key"] not in seen:
                seen.add(extra["key"])
                out.append(extra)
    return out


def names_hash(names: list[dict]) -> str:
    payload = sorted(
        (str(n.get("key") or ""), str(n.get("kind") or ""), bool(n.get("distinctive")))
        for n in names or []
    )
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


# ---------------------------------------------------------------------------
# 文本命中（逐字、带边界）
# ---------------------------------------------------------------------------

#: 2 字人名后面允许出现的字（虚词/常见动词/标点）——避免「林晚晴」被认成「林晚」
_NAME_FOLLOW_OK = frozenset(
    "的了是在也就都还又很最更而却但其该将这给从把被让向对和与跟以为所之且但只"
    "说笑看听走站戴攥蹲问答喊叫哭笑想觉知道来去上下进出回开合拿放递接摸望盯转"
    "不没有会能要可已曾正刚便才忽突猛轻悄连忙赶先再还总常从向朝冲退坐躺靠倚"
    "一二两三四五六七八九十几每某各这那左右前后里中上下内外边旁"
    "啊呀呢吧吗哦嗯嘛哈嘿喂诶"
)


def _norm_with_map(text: Any) -> tuple[str, list[int]]:
    """归一化（复刻 `normalize_text`：去空白标点、转小写）并保留每个字符的原文下标。"""
    raw = str(text or "")
    # 与 originality._PUNCT_RE 同口径：去掉空白与中英文标点
    from ..inspiration.originality import normalize_text

    out_chars: list[str] = []
    out_idx: list[int] = []
    for i, ch in enumerate(raw):
        n = normalize_text(ch)
        if not n:
            continue
        for c in n:
            out_chars.append(c)
            out_idx.append(i)
    return "".join(out_chars), out_idx


def count_name_occurrences(name_rec: dict, text: Any) -> int:
    """专名在文本里的**逐字**出现次数（2 字人名要求后接虚词/标点，防「林晚晴」误判）。"""
    key = str(name_rec.get("key") or proper_key(name_rec.get("name")))
    if not key:
        return 0
    norm, idx_map = _norm_with_map(text)
    if not norm:
        return 0
    is_weak_person = (
        str(name_rec.get("kind") or "") == "character" and len(key) == 2
    )
    count = 0
    start = 0
    while True:
        pos = norm.find(key, start)
        if pos < 0:
            break
        start = pos + 1
        if is_weak_person:
            nxt_pos = pos + len(key)
            if nxt_pos < len(norm):
                end_orig = idx_map[pos + len(key) - 1]
                next_orig = idx_map[nxt_pos]
                # 紧邻下一个汉字才算「可能粘成长名」；标点/空白隔开算边界
                if next_orig == end_orig + 1 and norm[nxt_pos] not in _NAME_FOLLOW_OK:
                    continue
        count += 1
    return count


def verify_quote(quote: Any, haystack: Any) -> bool:
    """逐字引用校验：quote（去空白小写后）必须逐字出现在候选标题/摘要里。"""
    from ..inspiration.originality import _norm_quote

    q = _norm_quote(quote)
    h = _norm_quote(haystack)
    return bool(q) and len(q) >= 2 and q in h


def _quote_window(name: str, text: str, *, limit: int = 60) -> str:
    """从候选文本里截一段**逐字**包含该名字的原文窗口（≤limit 字）。"""
    from ..inspiration.originality import _norm_quote

    raw = str(text or "")
    key = proper_key(name)
    if not raw or not key:
        return ""
    # 原文里可能带空白/标点：用归一化定位再回原窗口
    norm, idx_map = _norm_with_map(raw)
    pos = norm.find(key)
    if pos < 0:
        return ""
    orig_start = idx_map[pos]
    orig_end = idx_map[min(pos + len(key) - 1, len(idx_map) - 1)] + 1
    lo = max(0, orig_start - limit // 3)
    hi = min(len(raw), max(orig_end + limit // 3, lo + limit))
    quote = raw[lo:hi].strip()
    return quote if _norm_quote(quote) and _norm_quote(quote) in _norm_quote(raw) else ""


def candidate_hit_for_name(name_rec: dict, *, title: str, excerpt: str) -> dict | None:
    """单个专名是否命中某候选：返回 {where, quote}（须逐字校验通过），否则 None。

    规则：3 字及以上/非人名的专名 → 标题或摘要里逐字出现即命中；
    2 字人名是弱信号 → 标题命中、或摘要里 ≥2 次（且后接虚词/标点）才命中。
    """
    key = str(name_rec.get("key") or "")
    if not key:
        return None
    title = str(title or "")
    excerpt = str(excerpt or "")
    title_hits = count_name_occurrences(name_rec, title)
    excerpt_hits = count_name_occurrences(name_rec, excerpt)
    if title_hits < 1 and excerpt_hits < 1:
        return None
    where = "title" if title_hits >= 1 else "excerpt"
    text = title if where == "title" else excerpt
    quote = _quote_window(name_rec.get("name") or key, text)
    haystack = f"{title}\n{excerpt}"
    if not quote or not verify_quote(quote, haystack):
        # 逐字校验失败：不算命中（防模型/中间层编造引用）
        return None
    return {"where": where, "quote": quote}


def _work_key(cand: dict) -> str:
    """作品键：候选标题归一化；标题为空退回 URL 去重键（同一页算同一作品）。"""
    from ..inspiration.originality import candidate_title, _url_key

    title = candidate_title(cand.get("title") or "")
    tkey = proper_key(title)
    if tkey:
        return "t:" + tkey
    return "u:" + _url_key(str(cand.get("url") or ""))


def _work_title(cand: dict) -> str:
    from ..inspiration.originality import candidate_title

    title = (candidate_title(cand.get("title") or "") or str(cand.get("title") or "")
             or str(cand.get("url") or ""))
    return title.strip("《》〈〉「」『』 \t")


# ---------------------------------------------------------------------------
# 本地查重
# ---------------------------------------------------------------------------

def local_collisions(my_names: list[dict], other_names: list[dict],
                     other_texts: list[dict] | None = None) -> list[dict]:
    """本地查重（零成本）：完全同名 → warning 行（结构化）。

    `other_names`：其它项目 assets/outline 抽出的专名，每条
    `{name,key,kind,matched_title,source,source_id}`；
    `other_texts`：`inspiration_items` 的 `{title,text,source_id}`（无结构化专名的自由文本），
    按「专名在文本里逐字出现（2 字人名按 2 次/边界规则）」判定。
    """
    warnings: list[dict] = []
    by_key: dict[str, list[dict]] = {}
    for rec in other_names or []:
        key = str(rec.get("key") or proper_key(rec.get("name")))
        if key:
            by_key.setdefault(key, []).append(rec)
    seen: set[tuple[str, str]] = set()
    for rec in my_names or []:
        if not rec.get("distinctive"):
            continue
        key = str(rec.get("key") or "")
        for other in by_key.get(key, []):
            mark = (key, str(other.get("source_id") or other.get("matched_title")))
            if mark in seen:
                continue
            seen.add(mark)
            warnings.append({
                "proper_collision": True,
                "collision_kind": "exact",
                "scope": str(other.get("source") or "other_project"),
                "name": rec.get("name") or key,
                "name_key": key,
                "name_kind": rec.get("kind") or "",
                "matched_name": other.get("name") or key,
                "matched_kind": other.get("kind") or "",
                "matched_title": str(other.get("matched_title") or ""),
                "source_id": other.get("source_id"),
            })
        for text_rec in other_texts or []:
            title = str(text_rec.get("title") or "")
            text = f"{title}\n{text_rec.get('text') or ''}"
            n = count_name_occurrences(rec, text)
            weak = str(rec.get("kind") or "") == "character" and len(key) == 2
            if n < 1 or (weak and n < 2 and count_name_occurrences(rec, title) < 1):
                continue
            mark = (key, f"insp:{text_rec.get('source_id')}")
            if mark in seen:
                continue
            seen.add(mark)
            warnings.append({
                "proper_collision": True,
                "collision_kind": "exact",
                "scope": "local_inspiration",
                "name": rec.get("name") or key,
                "name_key": key,
                "name_kind": rec.get("kind") or "",
                "matched_name": rec.get("name") or key,
                "matched_kind": rec.get("kind") or "",
                "matched_title": title,
                "source_id": text_rec.get("source_id"),
                "occurrences": n,
            })
    return warnings


# ---------------------------------------------------------------------------
# 检索查重
# ---------------------------------------------------------------------------

def searchable_names(names: list[dict], *, limit: int = MAX_QUERIES * NAMES_PER_QUERY
                     ) -> list[dict]:
    """可检索专名：distinctive 且可跑检索；优先角色/组织/功法/称号，其次场景/道具。"""
    order = {"character": 0, "org": 1, "skill": 2, "title": 3, "scene": 4, "prop": 5}
    items = [n for n in names or [] if n.get("distinctive")]
    items.sort(key=lambda n: (order.get(str(n.get("kind") or ""), 9),
                              -len(str(n.get("key") or ""))))
    return items[:limit]


def build_name_queries(names: list[dict], *, max_queries: int = MAX_QUERIES,
                       per_query: int = NAMES_PER_QUERY) -> list[dict]:
    """把专名打包成少量精确查询：`"林晚" "沈砚舟" 小说 角色` / `"沈氏集团" 公司`。

    每条查询的专名用中文引号括起来（强制整名匹配），一组同类最多 per_query 个；
    总查询数 ≤ max_queries（超出的名字不搜，留给下次/更多查询）。
    """
    groups: dict[str, list[dict]] = {}
    for rec in searchable_names(names):
        groups.setdefault(str(rec.get("kind") or ""), []).append(rec)
    queries: list[dict] = []
    for kind in ("character", "org", "skill", "title", "scene", "prop"):
        recs = groups.get(kind) or []
        for i in range(0, len(recs), per_query):
            if len(queries) >= max_queries:
                break
            chunk = recs[i:i + per_query]
            quoted = " ".join(f"“{r.get('name')}”" for r in chunk)
            hint = query_hint_of(kind)
            suffix = "小说 " + hint if hint not in ("公司", "功法", "称号") else hint
            queries.append({
                "layer": "L1", "kind": kind, "query": f"{quoted} {suffix}".strip(),
                "names": [r.get("name") for r in chunk],
            })
        if len(queries) >= max_queries:
            break
    return queries[:max_queries]


async def _default_searcher(queries: list[dict]):
    """默认检索：复用 originality 的搜索通道（W382 起默认本地 SearXNG，
    候选直接用返回的 title/content；仅缺摘要时才逐 URL 补抓）。

    逐条查询并发跑（同一条通道、同样的失败分类与补抓逻辑），把各自的候选**全部**
    合并回来——`search_candidates` 一次传多条查询会按 `CANDIDATE_LIMIT=10` 轮转截断，
    专名查重要求逐名核对命中，不能丢候选。
    """
    import asyncio as _asyncio

    from ..inspiration.originality import SearchResult, search_candidates

    sem = _asyncio.Semaphore(3)

    async def _one(q: dict) -> Any:
        async with sem:
            return await search_candidates([q])

    results = await _asyncio.gather(*(_one(q) for q in queries),
                                    return_exceptions=True)
    merged = SearchResult()
    seen: set[str] = set()
    for q, res in zip(queries, results):
        if isinstance(res, BaseException):
            merged.errors.append(f"{q.get('layer')}:{type(res).__name__}:{str(res)[:80]}")
            merged.queries.append({
                "layer": q.get("layer"), "query": q.get("query"), "ok": False,
                "result_count": 0,
            })
            continue
        merged.queries.extend(list(res.queries or []))
        for err in res.errors or []:
            if err not in merged.errors:
                merged.errors.append(err)
        merged.no_tool_calls += int(res.no_tool_calls or 0)
        for c in res.candidates or []:
            key = str(getattr(c, "url", "") or "")
            if key and key in seen:
                continue
            seen.add(key)
            merged.candidates.append(c)
    return merged


def query_diagnostics(sr: Any, queries: list[dict]) -> dict:
    """从 SearchResult 里提取「检索是否可用/完整」的判据。"""
    qrows = list(getattr(sr, "queries", None) or [])
    errors = list(getattr(sr, "errors", None) or [])
    no_tool_calls = int(getattr(sr, "no_tool_calls", 0) or 0)
    failed = [str(q.get("query") or "") for q in qrows if not q.get("ok", False)]
    # 候选数：标题或摘要至少一项有内容（可用但可能没抓全）
    cands = []
    for c in getattr(sr, "candidates", None) or []:
        title = str(getattr(c, "title", "") or "")
        excerpt = str(getattr(c, "excerpt", "") or "")
        if title.strip() or excerpt.strip():
            cands.append(c)
    ok = bool(queries) and not errors and no_tool_calls == 0 and not failed
    return {
        "candidates": cands,
        "queries": qrows,
        "errors": errors,
        "no_tool_calls": no_tool_calls,
        "failed_queries": failed,
        "search_ok": ok,
        "checked_count": len(cands),
    }


def judge_search(names: list[dict], candidates: list[Any]) -> dict:
    """对候选逐个专名做逐字命中 → 按「同一作品命中专名数」判 blocked/review。

    返回 `{"hits": [...], "multi_name_works": [...], "matched_works": n}`。
    """
    cand_dicts: list[dict] = []
    for c in candidates or []:
        if isinstance(c, dict):
            cand_dicts.append(c)
        else:
            cand_dicts.append({
                "url": getattr(c, "url", "") or "",
                "title": getattr(c, "title", "") or "",
                "platform": getattr(c, "platform", "") or "",
                "excerpt": getattr(c, "excerpt", "") or "",
            })
    hits: list[dict] = []
    works: dict[str, dict] = {}
    distinguishable = [n for n in names or [] if n.get("distinctive")]
    for cand in cand_dicts:
        title = str(cand.get("title") or "")
        excerpt = str(cand.get("excerpt") or "")
        for rec in distinguishable:
            hit = candidate_hit_for_name(rec, title=title, excerpt=excerpt)
            if not hit:
                continue
            wkey = _work_key(cand)
            wtitle = _work_title(cand)
            weak_name = (str(rec.get("kind") or "") == "character"
                         and len(str(rec.get("key") or "")) == 2)
            row = {
                "proper_collision": True,
                "collision_kind": "exact",
                "scope": "search",
                "name": rec.get("name") or rec.get("key"),
                "name_key": rec.get("key") or "",
                "name_kind": rec.get("kind") or "",
                "name_weak": weak_name,
                "matched_name": rec.get("name") or rec.get("key"),
                "matched_title": wtitle,
                "work_key": wkey,
                "where": hit["where"],
                "quote": hit["quote"],
                "url": str(cand.get("url") or ""),
                "platform": str(cand.get("platform") or ""),
                "title": title,
            }
            hits.append(row)
            entry = works.setdefault(wkey, {"work_key": wkey, "matched_title": wtitle,
                                            "urls": [], "names": [], "weak_only": True})
            if row["url"] and row["url"] not in entry["urls"]:
                entry["urls"].append(row["url"])
            if row["name"] not in entry["names"]:
                entry["names"].append(row["name"])
            if not weak_name:
                entry["weak_only"] = False
    multi: list[dict] = []
    for wkey, entry in works.items():
        # 同一作品要 ≥2 个专名才 blocked；全是 2 字人名（弱信号）不升级——避免误判
        if len(entry["names"]) >= 2 and not entry.get("weak_only"):
            multi.append(entry)
            for row in hits:
                if row["work_key"] == wkey:
                    row["multi_name_work"] = True
                    row["work_names"] = list(entry["names"])
    return {"hits": hits, "multi_name_works": multi, "matched_works": len(works)}


def decide_search_status(*, hits: list[dict], multi_name_works: list[dict],
                         search_ok: bool, checked_count: int,
                         errors: list[str] | None = None) -> tuple[str, str, str]:
    """判定表 → (status, risk_level, reason_code)。

    - 同一作品命中 ≥2 个专名 → blocked / high
    - 任一命中 → review / medium
    - 检索失败/候选不足（无命中）→ unknown / unknown + 原因码
    - 否则 passed / low
    """
    if multi_name_works:
        return STATUS_BLOCKED, "high", "multi_name_same_work"
    if hits:
        return STATUS_REVIEW, "medium", "single_name_hit"
    if not search_ok:
        return STATUS_UNKNOWN, "unknown", "search_failed"
    if checked_count < MIN_SEARCH_CANDIDATES:
        return STATUS_UNKNOWN, "unknown", "insufficient_candidates"
    return STATUS_PASSED, "low", ""


def combine_status(local_warnings: list[dict], search_status: str) -> tuple[str, str]:
    """本地 warning + 检索结论 → 总状态。

    检索 blocked/unknown 优先；检索 review → review；检索 passed 但本地有重名
    → review（warning 级，不拦）；都干净 → passed。
    """
    if search_status in (STATUS_BLOCKED, STATUS_UNKNOWN, STATUS_REVIEW):
        risk = {"blocked": "high", "review": "medium", "unknown": "unknown"}[search_status]
        return search_status, risk
    if local_warnings:
        return STATUS_REVIEW, "medium"
    return STATUS_PASSED, "low"


# ---------------------------------------------------------------------------
# 落库（append-only）
# ---------------------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _jdump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


async def append_check(
    s, *, drama_id: str, scope: str, status: str, risk_level: str,
    proper_collision: bool, names: list[dict] | None = None,
    names_h: str = "", queries: list[dict] | None = None,
    hits: list[dict] | None = None, warnings: list[dict] | None = None,
    model: str = "", latency_ms: int = 0, error: str = "",
):
    """**只 INSERT** 一行检查记录（append-only：本模块没有任何 UPDATE/DELETE）。

    行后立即 flush（不 commit；由调用方决定事务边界）。
    """
    from ...db.models import DramaProperCheck

    row = DramaProperCheck(
        drama_id=str(drama_id), scope=str(scope), status=str(status),
        risk_level=str(risk_level), proper_collision=bool(proper_collision),
        names_hash=str(names_h or ""), checked_at=_now(),
        names_json=_jdump(list(names or [])),
        queries_json=_jdump(list(queries or [])),
        hits_json=_jdump(list(hits or [])),
        warnings_json=_jdump(list(warnings or [])),
        model=(model or None), prompt_version=PROMPT_VERSION,
        latency_ms=int(latency_ms or 0), error=(error or None),
    )
    s.add(row)
    await s.flush()
    return row


def _row_public(row: Any) -> dict:
    return {
        "id": int(getattr(row, "id", 0) or 0),
        "drama_id": str(getattr(row, "drama_id", "") or ""),
        "scope": str(getattr(row, "scope", "") or ""),
        "status": str(getattr(row, "status", "") or ""),
        "risk_level": str(getattr(row, "risk_level", "") or ""),
        "proper_collision": bool(getattr(row, "proper_collision", False)),
        "names_hash": str(getattr(row, "names_hash", "") or ""),
        "checked_at": getattr(row, "checked_at", None),
        "names": jload(getattr(row, "names_json", "[]"), []),
        "queries": jload(getattr(row, "queries_json", "[]"), []),
        "hits": jload(getattr(row, "hits_json", "[]"), []),
        "warnings": jload(getattr(row, "warnings_json", "[]"), []),
        "model": getattr(row, "model", None),
        "latency_ms": getattr(row, "latency_ms", None),
        "error": getattr(row, "error", None),
    }


async def latest_records(s, drama_id: str, *, scope: str | None = None,
                         names_h: str | None = None, limit: int = 20):
    """最新记录（`ORDER BY id DESC`）；append-only，最新即当前。"""
    from ...db.models import DramaProperCheck

    q = select(DramaProperCheck).where(DramaProperCheck.drama_id == str(drama_id))
    if scope:
        q = q.where(DramaProperCheck.scope == str(scope))
    if names_h:
        q = q.where(DramaProperCheck.names_hash == str(names_h))
    q = q.order_by(DramaProperCheck.id.desc()).limit(int(limit))
    return list((await s.execute(q)).scalars().all())


# ---------------------------------------------------------------------------
# 数据装载
# ---------------------------------------------------------------------------

async def _load_names_for(s, project) -> tuple[list[Any], list[dict]]:
    """项目 assets + outline → 专名清单。"""
    from ...db.models import DramaAsset

    assets = list((await s.execute(
        select(DramaAsset).where(DramaAsset.drama_id == project.id)
        .order_by(DramaAsset.kind, DramaAsset.id)
    )).scalars().all())
    outline = jload(getattr(project, "outline_json", "") or "{}", {})
    if not isinstance(outline, dict):
        outline = {}
    names = collect_project_names(assets, outline)
    return assets, names


async def _other_project_names(s, exclude_drama_id: str) -> tuple[list[dict], list[str]]:
    from ...db.models import DramaAsset, DramaProject

    projects = list((await s.execute(
        select(DramaProject).where(DramaProject.id != str(exclude_drama_id))
    )).scalars().all())
    out: list[dict] = []
    titles: list[str] = []
    for p in projects:
        titles.append(str(p.title or ""))
        assets = list((await s.execute(
            select(DramaAsset).where(DramaAsset.drama_id == p.id)
        )).scalars().all())
        o = jload(p.outline_json or "{}", {})
        names = collect_project_names(assets, o if isinstance(o, dict) else {})
        for n in names:
            if n.get("distinctive"):
                out.append({
                    **n, "matched_title": str(p.title or ""),
                    "source": "local_project", "source_id": str(p.id),
                })
    return out, titles


async def _inspiration_texts(s, project) -> list[dict]:
    """灵感条目的自由文本（排除本项目来源条目/关联条目）。"""
    from ...db.models import InspirationItem

    own_item = getattr(project, "source_inspiration_id", None)
    rows = list((await s.execute(select(InspirationItem))).scalars().all())
    out: list[dict] = []
    for it in rows:
        if own_item is not None and int(getattr(it, "id", 0)) == int(own_item):
            continue
        if str(getattr(it, "created_project_id", "") or "") == str(project.id):
            continue
        blob = "\n".join(str(x or "") for x in (
            getattr(it, "title", ""), getattr(it, "logline", ""),
            getattr(it, "theme", ""), getattr(it, "hook", ""),
            getattr(it, "protagonist_json", ""), getattr(it, "drama_payload_json", ""),
            getattr(it, "novel_payload_json", ""),
        ))
        pj_raw = str(getattr(it, "protagonist_json", "") or "")
        identity = ""
        try:
            pj = json.loads(pj_raw or "{}")
            if isinstance(pj, dict):
                identity = " ".join(str(pj.get(k) or "") for k in
                                    ("identity", "desire", "protagonist"))
                # 只取 identity/protagonist 的开头（人物名在 identity 开头）
        except (TypeError, ValueError):
            identity = pj_raw[:120]
        out.append({
            "source_id": int(getattr(it, "id", 0) or 0),
            "title": str(getattr(it, "title", "") or ""),
            "text": blob,
            "identity": identity[:300],
        })
    return out


def _extract_inspiration_names(items_texts: list[dict]) -> list[dict]:
    """从灵感条目自由文本抽出的专名（用于「已用名清单」与本地 exact 比对）。

    只认高置信证据：identity / protagonist 字段的**开头名字**、带身份前缀的名字
    （「少年张羽」）、引号里的名字、以及后缀模式（宗/集团/诀/真人…）。
    """
    out: list[dict] = []
    for it in items_texts or []:
        per_item = extract_names_from_text(
            it.get("text") or "", source="inspiration", quoted=False)
        identity = str(it.get("identity") or "")
        for m in _LEADING_NAME_RE.finditer(identity):
            if m.group(1) in _PERSON_NAME_BLACKLIST:
                continue
            cls = classify_name(m.group(1), "character")
            if cls["distinctive"]:
                per_item.append({**cls, "source": "inspiration_identity"})
        for m in _ROLE_NAME_RE.finditer(identity):
            if m.group(1) in _PERSON_NAME_BLACKLIST:
                continue
            cls = classify_name(m.group(1), "character")
            if cls["distinctive"]:
                per_item.append({**cls, "source": "inspiration_identity"})
        seen: set[str] = set()
        for n in per_item:
            key = str(n.get("key") or "")
            if not key or key in seen:
                continue
            seen.add(key)
            out.append({
                **n, "matched_title": it.get("title") or "",
                "source": "local_inspiration", "source_id": it.get("source_id"),
            })
    return out


async def used_names_for_prompt(s, exclude_drama_id: str,
                                limit: int = USED_NAMES_PROMPT_LIMIT) -> list[str]:
    """「已用名清单」（生成侧注入，禁止重名）：其它项目 assets/outline 专名 +
    灵感条目抽出的专名（只收 distinctive）。"""
    others, _titles = await _other_project_names(s, exclude_drama_id)
    insp = _extract_inspiration_names(await _inspiration_texts(s, exclude_drama_id))
    # 灵感条目的标题（作品名）不进专名清单（标题撞名是另一条硬信号）
    seen: set[str] = set()
    out: list[str] = []
    for rec in list(others) + list(insp):
        if not rec.get("distinctive"):
            continue
        key = str(rec.get("key") or "")
        name = str(rec.get("name") or "")
        if not key or key in seen or not name:
            continue
        seen.add(key)
        out.append(name)
    return out[:limit]


# ---------------------------------------------------------------------------
# 检查执行
# ---------------------------------------------------------------------------

async def run_local_check(s, project, *, names: list[dict] | None = None,
                          names_h: str = "", model: str = "") -> dict:
    """本地查重（零成本）：追加一条 scope=local 记录，返回结构化结果。"""
    t0 = time.monotonic()
    if names is None:
        _assets, names = await _load_names_for(s, project)
    if not names_h:
        names_h = names_hash(names)
    other_names, _titles = await _other_project_names(s, project.id)
    insp = _extract_inspiration_names(await _inspiration_texts(s, project))
    texts = await _inspiration_texts(s, project)
    warnings = local_collisions(names, other_names + insp, texts)
    status = STATUS_REVIEW if warnings else STATUS_PASSED
    risk = "medium" if warnings else "low"
    # 名字级清单（含被跳过的泛称，便于前端/排查）
    row = await append_check(
        s, drama_id=str(project.id), scope="local", status=status,
        risk_level=risk, proper_collision=bool(warnings), names=names,
        names_h=names_h, warnings=warnings,
        model=model, latency_ms=int((time.monotonic() - t0) * 1000),
    )
    if warnings:
        logger.warning(
            "[drama] 专名本地查重命中 %d 条（drama=%s）：%s", len(warnings),
            str(project.id)[:8],
            "；".join(
                f"{w['name']}↔《{w.get('matched_title')}》" for w in warnings[:5]),
        )
    return _row_public(row)


async def run_search_check(s, project, *, names: list[dict] | None = None,
                           names_h: str = "", searcher=None, queries: list[dict] | None = None,
                           model: str = "") -> dict:
    """检索查重：打包专名 → 检索 → 逐字校验 → 判定 → 追加 scope=search 记录。"""
    t0 = time.monotonic()
    if names is None:
        _assets, names = await _load_names_for(s, project)
    if not names_h:
        names_h = names_hash(names)
    queries = list(queries) if queries is not None else build_name_queries(names)
    searchable = searchable_names(names)
    if not queries:
        # 没有可检索专名：不调检索，直接 passed（全部是泛称）
        row = await append_check(
            s, drama_id=str(project.id), scope="search", status=STATUS_PASSED,
            risk_level="low", proper_collision=False, names=names, names_h=names_h,
            queries=[], hits=[], warnings=[], model=model,
            latency_ms=int((time.monotonic() - t0) * 1000),
        )
        return _row_public(row)
    searcher = searcher or _default_searcher
    try:
        sr = await searcher(queries)
    except Exception as e:  # noqa: BLE001
        sr = None
        err = f"search_failed:{type(e).__name__}"
    else:
        err = ""
    if sr is None:
        diag = {"candidates": [], "queries": [], "errors": [err],
                "no_tool_calls": 0, "failed_queries": [], "search_ok": False,
                "checked_count": 0}
    else:
        diag = query_diagnostics(sr, queries)
    judged = judge_search(searchable, diag["candidates"])
    status, risk, reason = decide_search_status(
        hits=judged["hits"], multi_name_works=judged["multi_name_works"],
        search_ok=diag["search_ok"], checked_count=diag["checked_count"],
        errors=diag["errors"],
    )
    error_text = ""
    if status == STATUS_UNKNOWN:
        detail = ";".join(diag["errors"][:4]) or ""
        if diag["failed_queries"]:
            detail += (";" if detail else "") + f"failed_queries={len(diag['failed_queries'])}"
        if diag["no_tool_calls"]:
            detail += (";" if detail else "") + f"no_tool_calls={diag['no_tool_calls']}"
        error_text = (
            f"{reason}: checked={diag['checked_count']}/{MIN_SEARCH_CANDIDATES} "
            f"queries={len(queries)} {detail}"
        ).strip()[:1000]
    row = await append_check(
        s, drama_id=str(project.id), scope="search", status=status,
        risk_level=risk, proper_collision=bool(judged["hits"]),
        names=names, names_h=names_h, queries=queries, hits=judged["hits"],
        warnings=[], model=model,
        latency_ms=int((time.monotonic() - t0) * 1000), error=error_text,
    )
    out = _row_public(row)
    out["multi_name_works"] = judged["multi_name_works"]
    out["search_reason"] = reason
    out["checked_candidates"] = diag["checked_count"]
    if status == STATUS_BLOCKED:
        logger.warning(
            "[drama] 专名检索查重 blocked：drama=%s 同一作品命中多个专名：%s",
            str(project.id)[:8],
            "；".join(f"《{w['matched_title']}》={'/'.join(w['names'])}"
                     for w in judged["multi_name_works"][:3]),
        )
    elif status == STATUS_REVIEW:
        logger.warning(
            "[drama] 专名检索查重 review：drama=%s 命中 %d 条：%s",
            str(project.id)[:8], len(judged["hits"]),
            "；".join(f"{h['name']}↔《{h['matched_title']}》"
                     for h in judged["hits"][:5]),
        )
    return out


def _record_reusable(row: Any, names_h: str, *, now: datetime | None = None) -> bool:
    if str(getattr(row, "names_hash", "") or "") != names_h:
        return False
    if str(getattr(row, "status", "") or "") not in (
        STATUS_PASSED, STATUS_REVIEW, STATUS_BLOCKED
    ):
        return False
    checked = getattr(row, "checked_at", None)
    if checked is None:
        return False
    age = (now or _now()) - checked
    return age <= timedelta(hours=REUSE_HOURS)


async def evaluate_proper_names(
    s, project, *, searcher=None, queries: list[dict] | None = None,
    model: str = "", force: bool = False,
) -> dict:
    """跑（或复用）一次完整查重：本地 + 检索。返回合并后的结构化结论。

    - 名称未变且 24h 内已有 search 记录（非 unknown）→ 复用，不再发检索；
    - 每次都补齐缺失的 local 记录；
    - 返回 `{status, risk_level, proper_collision, names_hash, local: row, search: row,
      hits, warnings, multi_name_works, reused}`。
    """
    _assets, names = await _load_names_for(s, project)
    names_h = names_hash(names)
    latest_search = (await latest_records(
        s, project.id, scope="search", names_h=names_h, limit=1))
    latest_local = (await latest_records(
        s, project.id, scope="local", names_h=names_h, limit=1))
    reused = False
    if (not force) and latest_search and _record_reusable(latest_search[0], names_h):
        search_row = _row_public(latest_search[0])
        local_row = _row_public(latest_local[0]) if latest_local else await run_local_check(
            s, project, names=names, names_h=names_h, model=model)
        reused = True
    else:
        local_row = await run_local_check(
            s, project, names=names, names_h=names_h, model=model)
        search_row = await run_search_check(
            s, project, names=names, names_h=names_h, searcher=searcher,
            queries=queries, model=model)
    local_warnings = list(local_row.get("warnings") or [])
    search_status = str(search_row.get("status") or STATUS_UNKNOWN)
    status, risk = combine_status(local_warnings, search_status)
    hits = list(search_row.get("hits") or [])
    return {
        "drama_id": str(project.id), "names_hash": names_h,
        "status": status, "risk_level": risk,
        "proper_collision": bool(hits or local_warnings),
        "local": local_row, "search": search_row,
        "hits": hits, "warnings": local_warnings,
        "multi_name_works": list(search_row.get("multi_name_works") or []),
        "names": names, "reused": reused,
    }


class ProperNameCollisionError(RuntimeError):
    """专名查重闸门拦截（出图前）。`code` ∈ PROPER_NAME_BLOCKED / PROPER_NAME_UNKNOWN。"""

    def __init__(self, drama_id: str, status: str, *, message: str = "",
                 record_id: int | None = None, hits: list[dict] | None = None,
                 warnings: list[dict] | None = None):
        self.drama_id = str(drama_id)
        self.status = str(status)
        self.record_id = record_id
        self.hits = list(hits or [])
        self.warnings = list(warnings or [])
        self.code = ("PROPER_NAME_BLOCKED" if status == STATUS_BLOCKED
                     else "PROPER_NAME_UNKNOWN")
        super().__init__(message or f"专名查重未通过：{status}")


def _gate_message(result: dict) -> str:
    status = str(result.get("status") or "")
    hits = list(result.get("hits") or [])
    warnings = list(result.get("warnings") or [])
    multi = list(result.get("multi_name_works") or [])
    if status == STATUS_BLOCKED:
        parts = [
            f"《{m.get('matched_title')}》命中 {len(m.get('names') or [])} 个专名"
            f"（{'、'.join(m.get('names') or [])}）"
            for m in multi[:3]
        ]
        return (
            "专名查重未通过（blocked/high）：同一作品命中多个专名——"
            + "；".join(parts)
            + "。出图前请先改名（角色/场景/道具名都要避开该作品），再重试出图。"
        )
    if status == STATUS_UNKNOWN:
        return (
            "专名查重未能完成（unknown）：检索通道不可用或候选不足，无法确认专名是否撞名，"
            "本次不出图（不放行也不误判）。请稍后重试；若持续失败请检查检索通道配置。"
            f"（{result.get('search', {}).get('error') or ''}）"
        )
    if status == STATUS_REVIEW:
        bits = []
        if hits:
            bits.append("检索命中：" + "；".join(
                f"{h.get('name')}↔《{h.get('matched_title')}》" for h in hits[:4]))
        if warnings:
            bits.append("本地重名：" + "；".join(
                f"{w.get('name')}↔《{w.get('matched_title')}》" for w in warnings[:4]))
        return "专名查重提示（review/medium，不拦出图）：" + "；".join(bits)
    return "专名查重通过"


async def ensure_proper_gate(
    drama_id: str, *, stage: str = "", mode: str | None = None,
    searcher=None, force: bool = False, model: str = "",
) -> dict | None:
    """出图前专名查重闸门（pipeline 在 assets / shots 阶段开头调用）。

    - `mode=off`：不跑、不写记录、返回 None；
    - `mode=warn`：跑并追加记录，从不抛错；
    - `mode=block`（默认）：`blocked` 与 `unknown` 抛 `ProperNameCollisionError`
      拦住出图；`review` 只记 warning 日志并放行。
    """
    from ...db.models import DramaProject
    from ...db.session import get_session_factory

    mode = str(mode or proper_mode()).strip().lower()
    if mode not in PROPER_GATE_MODES:
        mode = MODE_WARN
    if mode == MODE_OFF:
        return None
    t0 = time.monotonic()
    factory = get_session_factory()
    async with factory() as s:
        project = await s.get(DramaProject, str(drama_id))
        if project is None:
            return None
        result = await evaluate_proper_names(
            s, project, searcher=searcher, force=force, model=model)
        await s.commit()
    result["mode"] = mode
    result["stage"] = stage
    result["latency_ms"] = int((time.monotonic() - t0) * 1000)
    msg = _gate_message(result)
    if result["status"] == STATUS_REVIEW:
        logger.warning("[drama] %s（stage=%s drama=%s）", msg, stage, str(drama_id)[:8])
    elif result["status"] == STATUS_PASSED:
        logger.info("[drama] %s（stage=%s drama=%s reused=%s）",
                    msg, stage, str(drama_id)[:8], result.get("reused"))
    if mode == MODE_BLOCK and result["status"] in (STATUS_BLOCKED, STATUS_UNKNOWN):
        raise ProperNameCollisionError(
            str(drama_id), result["status"], message=msg,
            record_id=int((result.get("search") or {}).get("id") or 0) or None,
            hits=result.get("hits"), warnings=result.get("warnings"),
        )
    return result


async def proper_gate_view(s, drama_id: str) -> dict:
    """只读视图（接口/排查用）：最新 local / search 记录 + 合成结论。"""
    from ...db.models import DramaProject

    project = await s.get(DramaProject, str(drama_id))
    if project is None:
        return {}
    _assets, names = await _load_names_for(s, project)
    names_h = names_hash(names)
    local_rows = await latest_records(s, drama_id, scope="local", names_h=names_h, limit=1)
    search_rows = await latest_records(s, drama_id, scope="search", names_h=names_h, limit=1)
    local_row = _row_public(local_rows[0]) if local_rows else None
    search_row = _row_public(search_rows[0]) if search_rows else None
    if search_row:
        search_row["multi_name_works"] = _multi_from_hits(
            search_row.get("hits") or [])
    warnings = list((local_row or {}).get("warnings") or [])
    hits = list((search_row or {}).get("hits") or [])
    status, risk = combine_status(
        warnings, str((search_row or {}).get("status") or STATUS_UNKNOWN))
    return {
        "drama_id": str(drama_id), "names_hash": names_h,
        "names": names, "status": status, "risk_level": risk,
        "proper_collision": bool(hits or warnings),
        "local": local_row, "search": search_row,
        "hits": hits, "warnings": warnings,
        "multi_name_works": (search_row or {}).get("multi_name_works") or [],
    }


def _multi_from_hits(hits: list[dict]) -> list[dict]:
    works: dict[str, dict] = {}
    for h in hits:
        if not h.get("multi_name_work"):
            continue
        wkey = str(h.get("work_key") or "")
        entry = works.setdefault(wkey, {
            "work_key": wkey, "matched_title": h.get("matched_title") or "",
            "urls": [], "names": list(h.get("work_names") or [h.get("name")]),
        })
        if h.get("url") and h["url"] not in entry["urls"]:
            entry["urls"].append(h["url"])
        if h.get("name") and h["name"] not in entry["names"]:
            entry["names"].append(h["name"])
    return list(works.values())