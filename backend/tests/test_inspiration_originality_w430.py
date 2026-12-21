"""W430：原创检索词必须剔除未解析占位符。

背景：新灵感文本里的实名是 `{{KINDn}}` 占位符（起名阶段才渲染），但
`build_queries` 直接把要素切词，`{{ORG2}}` 被 `_query_terms` 当成 8 字符的
「关键词」送进搜索。生产证据：`inspiration_originality_check` id=39（item 34）
第一条 query 为 `{{ORG2}} 无品抄档小吏 小说`。

本文件锁三件事：
1. `_strip_placeholders` 删的是「整段占位符」（连内部 `ORG2` 一起删），
   半截花括号兜底，普通文本原样返回；
2. 占位符不进入任何 query，纯占位符要素被跳过、不影响其它层的正常出词；
3. 无占位符的既有行为（普通字段、繁体标题）逐字不变。
"""
import pytest

from app.services.inspiration import originality as orig
from app.services.inspiration.originality import OriginalityElements


def _elements(**kw) -> OriginalityElements:
    base = dict(
        title_core="老居民楼拆迁风波中五户人家的烟火气",
        protagonist_identity="老居民楼里的普通水电工，四十岁，单身，照顾瘫痪父亲",
        core_conflict="开发商施压拆迁与邻里利益分歧下，主角想保住房子和街坊不被拆散",
        world_rule="对楼里每户人家的隐秘困境了如指掌，成为唯一能串联起所有人的纽带",
        key_prop="水电工因熟知每户隐秘困境成为串联所有人的纽带",
        unique_combination="对楼里每户人家的隐秘困境了如指掌，成为唯一能串联起所有人的纽带",
        proper_nouns=[],
        era="",
    )
    base.update(kw)
    return OriginalityElements(**base)


def _item(**kw) -> dict:
    base = {"title": "烟火人间", "genre_major": "现实"}
    base.update(kw)
    return base


# --- 生产 id=39 同形数据（item 34「抄档小吏的旧账反杀」） -------------------

_PROD_ELEMENTS = OriginalityElements(
    title_core="抄档小吏凭一页旧档翻案，反杀权臣",
    protagonist_identity="{{ORG2}}的无品抄档小吏，父亲被构陷通敌、死于发配途中。",
    core_conflict="小吏要洗清父冤并让换报者当朝认账，权臣把持枢务、杀灭证口。",
    world_rule="枢务由权臣把持，碰过旧档者可能病故；证据一露便有人毁档。",
    key_prop="一页被人换下的边关军报旧档，及脑中记下的三十年黄册数目。",
    unique_combination="抄档小吏的算数与纸纹识伪，加旧档翻案，从账簿一路查到御前。",
    proper_nouns=["{{ORG1}}", "{{ORG2}}", "{{P2}}", "{{SKILL1}}", "{{ITEM1}}"],
    era="架空历史（古代王朝）",
)
_PROD_ITEM = {"title": "抄档小吏的旧账反杀", "genre_major": "历史"}

_ALL_KINDS = ("P", "SECT", "ORG", "PET", "BEAST", "PLACE",
              "SKILL", "ITEM", "TITLE", "WORK")


# --- 1. `_strip_placeholders` 单元 ------------------------------------------


@pytest.mark.parametrize("kind", _ALL_KINDS)
def test_strip_placeholders_drops_whole_span(kind):
    """整段删除：花括号与内部文本一起删，不留 `ORG2` 这类残词。"""
    assert orig._strip_placeholders("{{%s1}}的无品小吏" % kind) == "的无品小吏"
    assert orig._strip_placeholders("前{{%s12}}后" % kind) == "前后"


def test_strip_placeholders_removes_every_occurrence():
    raw = "{{P1}}是{{ORG2}}的抄档小吏，{{ORG2}}把持枢务"
    cleaned = orig._strip_placeholders(raw)
    assert cleaned == "是的抄档小吏，把持枢务"
    assert "{{" not in cleaned and "}}" not in cleaned
    assert "P1" not in cleaned and "ORG2" not in cleaned


def test_strip_placeholders_handles_half_braces():
    """半截/语法错误的双花括号也别送进搜索（L0 校验仍会拦，但查询构造要兜住）。"""
    for raw in ("{{P1} 残档", "残档 P2}}", "{{org1}} 残档", "{{P01}} 残档"):
        cleaned = orig._strip_placeholders(raw)
        assert "{" not in cleaned and "}" not in cleaned, cleaned
        assert "残档" in cleaned


def test_strip_placeholders_leaves_plain_text_untouched():
    """无占位符文本逐字原样（含繁体、标点、空格差异）。"""
    for text in (
        "重生之將門毒後",
        "老居民楼里的普通水电工，四十岁，单身",
        " 前后空格 保留 ",
        "",
    ):
        assert orig._strip_placeholders(text) == text


def test_strip_placeholders_accepts_none_and_non_str():
    assert orig._strip_placeholders(None) == ""
    assert orig._strip_placeholders(123) == "123"


# --- 2. build_queries：占位符不进任何 query ---------------------------------

_PLACEHOLDER_MARKS = ("{{", "}}", "ORG1", "ORG2", "P2", "SKILL1", "ITEM1")


def _assert_clean(qs: list[dict[str, str]]) -> None:
    assert len(qs) == orig.QUERY_COUNT
    texts = [q["query"] for q in qs]
    assert len(set(texts)) == len(texts)
    for t in texts:
        for mark in _PLACEHOLDER_MARKS:
            assert mark not in t, f"{mark} leaked into query: {t}"
        assert "  " not in t
        assert len(t) <= 25, t
        assert t.split(" ")[0] not in {"小说", "短剧", "设定", "作品"}


def test_build_queries_prod_shape_has_no_placeholders():
    """生产 id=39 同形数据：旧版首条 query 是 `{{ORG2}} 无品抄档小吏 小说`。"""
    qs = orig.build_queries(_PROD_ELEMENTS, _PROD_ITEM)
    _assert_clean(qs)
    texts = [q["query"] for q in qs]
    # 标题查询：工作标题本身零占位符，保持第一位
    assert texts[0] == "抄档小吏的旧账反杀 小说"
    # 旧首条 `{{ORG2}} 无品抄档小吏 小说` 被清洗成真实词块
    assert "{{ORG2}} 无品抄档小吏 小说" not in texts
    assert any("无品抄档小吏" in t for t in texts)


def test_build_queries_skips_pure_placeholder_field():
    """纯占位符要素删完即空串 → 该层跳过，不产生占位符查询也不挤占其它词。"""
    el = _elements(protagonist_identity="{{P1}}")
    qs = orig.build_queries(el, _item())
    _assert_clean(qs)
    texts = [q["query"] for q in qs]
    # 身份层原本是 `ident 2 词 + rule 1 词`，ident 变空后退化为 rule 一条
    assert "老居民楼 里的普通水电工 对楼里每户人家 小说" not in texts
    assert "对楼里每户人家 小说" in texts


def test_build_queries_pure_placeholder_prop_falls_back_to_rule():
    """`key_prop` 只有占位符时兜底到 world_rule，而不是留下 `{{ITEM1}}` 残渣。"""
    el = _elements(key_prop="{{ITEM1}}", unique_combination="{{ITEM1}}")
    qs = orig.build_queries(el, _item())
    _assert_clean(qs)
    texts = [q["query"] for q in qs]
    assert "对楼里每户人家 隐秘困境了如指掌 设定" in texts


def test_build_queries_all_placeholders_title_only():
    """要素全是占位符时只剩标题查询（+题材 head 兜底），绝不拼出占位符。"""
    el = OriginalityElements(
        title_core="{{TITLE1}}",
        protagonist_identity="{{P1}}",
        core_conflict="{{ORG1}}",
        world_rule="{{ORG2}}",
        key_prop="{{ITEM1}}",
        unique_combination="{{SKILL1}}",
        proper_nouns=["{{P2}}", "{{PLACE1}}"],
        era="{{PLACE1}}",
    )
    qs = orig.build_queries(el, _item())
    texts = [q["query"] for q in qs]
    assert texts[0] == "烟火人间 小说"
    for t in texts:
        for mark in _PLACEHOLDER_MARKS + ("{{", "}}"):
            assert mark not in t, t


# --- 3. 既有行为逐字不变 ----------------------------------------------------

def test_build_queries_unchanged_without_placeholders():
    """普通字段（无占位符）输出与 W289 之后逐字一致，不受 W430 影响。"""
    qs = orig.build_queries(_elements(), _item())
    assert [q["query"] for q in qs] == [
        "烟火人间 小说",
        "现实 开发商施压拆迁 与邻里利益分歧 小说",
        "老居民楼 里的普通水电工 对楼里每户人家 小说",
        "对楼里每户人家 隐秘困境了如指掌 设定",
        "开发商施压拆迁 与邻里利益分歧 短剧",
        "老居民楼拆迁风波 中五户人家 作品",
    ]


def test_build_queries_traditional_title_passes_through():
    """繁体标题原样进首条查询（W430 不做繁简折叠，折叠只在查重比较键里）。"""
    qs = orig.build_queries(_elements(), _item(title="重生之將門毒後"))
    assert qs[0]["query"] == "重生之將門毒後 小说"


def test_build_queries_title_placeholder_is_stripped():
    """工作标题契约上零占位符；老数据若带占位符也不能整条查询只剩「 小说」。"""
    qs = orig.build_queries(_elements(), _item(title="{{WORK1}}"))
    texts = [q["query"] for q in qs]
    assert "{{WORK1}} 小说" not in texts
    assert texts[0] != "小说"
    _assert_clean(qs)
