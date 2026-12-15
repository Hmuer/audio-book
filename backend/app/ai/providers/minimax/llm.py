import contextvars
import json
import asyncio
import logging
import time
from pathlib import Path
from typing import Type, TypeVar, Optional, Any, Callable
import httpx
from pydantic import BaseModel, ValidationError

from ....core.config import settings
from ...base import (
    BaseLLMProvider,
    LLMQuotaExhaustedError,
    LLMContentRejectedError,
    LLMImageUnsupportedError,
    LLMTruncatedError,
    LLMUsage,
    LLMTextResult,
    image_input_capability,
)

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

# W197：当前协程附带的图片 message parts（OpenAI image_url 片段）。
# 用 contextvar 把图片带进现有 chat_structured 的重试/解析主循环，不修改它的签名。
_image_parts_ctx: contextvars.ContextVar[tuple[dict, ...] | None] = contextvars.ContextVar(
    "llm_image_parts", default=None,
)

#: 网关 400/415 报文里出现这些字样 → 判定为「模型/通道不支持图片」。
_IMAGE_REJECT_HINTS = (
    "image", "vision", "multimodal", "image_url", "图片", "图文", "视觉",
)


# 全局并发限流 semaphore：模块级单例，确保所有 LLM 调用（无论从哪发起）
# 都被强制串行/限流。默认 LLM_MAX_CONCURRENCY=1，避免按量套餐 RPM 触发 429。
def _build_llm_semaphore() -> asyncio.Semaphore:
    n = max(1, int(settings.LLM_MAX_CONCURRENCY))
    return asyncio.Semaphore(n)


_llm_sem: asyncio.Semaphore | None = None
# H-1：记录创建 sem 时的并发值；与当前 settings 不一致则重建（热更新）
_llm_sem_value: int = 0


# ---------------------------------------------------------------------
# H-22 402 配额熔断：MiniMax Token Plan 等按周期计费套餐额度用完时，
# 窗口内（约 5h）所有调用必然 402，重试只会刷日志。首个 402 打开熔断，
# _quota_blocked_until 之前的所有调用**不发 HTTP、瞬间失败、不打日志**
# （快速失败静默：熔断打开事件本身已记过一次 WARNING）；到期后放一次
# 真实调用探测，配额已重置则自动恢复，仍未重置则重新熔断（再记一行）。
# 业务层（prepare）捕获 LLMQuotaExhaustedError 后中止流水线并保住 checkpoint。
# ---------------------------------------------------------------------
_quota_blocked_until: float = 0.0


def _is_token_plan_rate_limit(status_code: int | None, message: str) -> bool:
    """识别 MiniMax 2062：Token Plan 套餐级限流，不是普通瞬时 429。

    普通 429 仍按指数退避重试；2062/Token Plan 文案在窗口内持续返回，
    若按普通 429 处理，会让每个章节再发 3 次请求并浪费大量时间。
    """
    if status_code != 429:
        return False
    text = (message or "").lower()
    return "2062" in text or "token plan" in text or "token_plan" in text


def reset_quota_breaker() -> None:
    """手动/测试用：清掉 402 熔断状态（下一次调用直接发真实 HTTP）。"""
    global _quota_blocked_until
    _quota_blocked_until = 0.0


def _quota_breaker_secs() -> int:
    return max(1, int(getattr(settings, "LLM_QUOTA_RETRY_SECS", 300) or 300))


def _open_quota_breaker() -> None:
    global _quota_blocked_until
    _quota_blocked_until = time.monotonic() + _quota_breaker_secs()


# ---------------------------------------------------------------------
# MiniMax「Token Plan 速率限制」(HTTP 429 + 错误码 2062) 不是「额度用完」，
# 而是**速率/并发超限**（官方文案：请升级套餐或切换按量付费）。正确处理：
# 不熔断 5h、不中止流程，而是**动态降并发 + 指数退避重试**，成功后逐步恢复。
# 否则用户明明套餐只用 11% 却报「配额耗尽」。
# ---------------------------------------------------------------------
_rate_cap: int | None = None   # 动态并发上限（None=跟随 settings）
_rate_success_streak: int = 0


def _base_llm_concurrency() -> int:
    try:
        return max(1, int(settings.LLM_MAX_CONCURRENCY))
    except Exception:
        return 1


def _effective_llm_concurrency() -> int:
    base = _base_llm_concurrency()
    return min(base, _rate_cap) if _rate_cap is not None else base


def reset_rate_cap() -> None:
    """手动/测试用：清掉动态并发降级。"""
    global _rate_cap, _rate_success_streak
    _rate_cap = None
    _rate_success_streak = 0


def _reduce_rate_cap() -> None:
    """遇到 2062 → 并发减半（最低 1），缓解速率/并发超限。"""
    global _rate_cap, _rate_success_streak
    base = _base_llm_concurrency()
    cur = _rate_cap if _rate_cap is not None else base
    new = max(1, cur // 2)
    _rate_cap = new
    _rate_success_streak = 0
    logger.warning(
        f"[LLM] Token Plan 速率限制(2062)：动态降并发 {cur} -> {new}（非配额耗尽，退避重试）"
    )


def _note_llm_success() -> None:
    """连续成功 20 次后并发 +1，逐步恢复到 settings 上限。"""
    global _rate_cap, _rate_success_streak
    if _rate_cap is None:
        return
    _rate_success_streak += 1
    if _rate_success_streak >= 20:
        _rate_success_streak = 0
        base = _base_llm_concurrency()
        if _rate_cap < base:
            _rate_cap += 1
            logger.info(f"[LLM] Token Plan 速率恢复中：并发 -> {_rate_cap}/{base}")


def _get_llm_sem() -> asyncio.Semaphore:
    """惰性初始化 semaphore（在事件循环内创建，避免跨循环报错）。

    H-1 热更新：settings.LLM_MAX_CONCURRENCY 变化时立即重建 —— 用户在设置页
    调高/调低并发**不需要重启后端**。旧 sem 由在飞请求的持有者自然释放（不中断
    在飞请求）；新请求立即按新并发度限流。
    额外：遇 2062 速率限制时按 `_effective_llm_concurrency()` 动态降并发。
    """
    global _llm_sem, _llm_sem_value
    n = _effective_llm_concurrency()
    if _llm_sem is None or _llm_sem_value != n:
        _llm_sem = asyncio.Semaphore(n)
        _llm_sem_value = n
    return _llm_sem



# =====================================================================
# H-24 响应抢救（salvage）：partial > total loss
#
# 实测（app.log 2026-10-09，383 章剑来）：模型大批量结构化输出时
# 「整体校验失败 → 整批作废 → 全量重试 3×」是最大的 token/时间浪费源——
#   - 对白批 200k 字符 prompt × 3 服务重试 × 3 provider 重试，606~1188 条
#     校验错（部分 dialogues 缺 anchor）→ 14 章全丢；ReadTimeout 600s × 3
#   - 润色 diff 频繁返回裸数组/键名偏差（`data: Field required`）→ 30+ 次重试
#   - 语音指令批撞 8k token 上限被截断 → JSON 不可解析 → 整批丢
# 抢救三层（只对『唯一 list[BaseModel] 字段』的包裹 schema 生效，全部
# 主业务 schema 均是该形状——_ListWrapper / _Wrapper / PolishDiffResult /
# DialogueBatchResponse / VoiceInstructionBatchResponse / 音色推荐 _Wrapper）：
#   S1 形状归一化（零损失）：裸数组包 {field:[...]} / 键名不对重命名 / 
#      field 是 dict 且只含一个 list → 解包
#   S2 逐条丢弃：合法条目留下、非法条目丢弃（嵌套 list 字段递归，如
#      ChapterDialogueBatchResult.dialogues）；保留 ≥50% 才算成功（防把
#      纯垃圾响应当成功吞掉本该重试的机会）
#   S3 不可解析兜底：整体 JSON 解析失败（截断/夹杂垃圾）时，把响应里
#      所有括号平衡的片段逐个按 item 校验，能过的凑成响应（截断的尾巴
#      条目天然不是平衡片段、自动丢弃）
# 抢救成功一律打一行 WARNING（schema/kept/dropped），失败照旧走重试。
# =====================================================================

def _scan_balanced_blobs(s: str) -> list[tuple[int, int, str]]:
    """扫描 s 中所有「括号平衡」的 JSON 片段（对象或数组），返回 (start, end, blob)。

    与贪婪正则的本质区别：字符串里的转义引号 / 孤立花括号不会误配；
    截断响应的最后一个不完整条目因括号不平衡天然不会入选。
    """
    n = len(s)
    out: list[tuple[int, int, str]] = []
    i = 0
    while i < n:
        ch = s[i]
        if ch not in "[{":
            i += 1
            continue
        open_ch = ch
        close_ch = "]" if open_ch == "[" else "}"
        depth = 0
        in_str = False
        escape_next = False
        j = i
        while j < n:
            c = s[j]
            if in_str:
                if escape_next:
                    escape_next = False
                elif c == "\\":
                    escape_next = True
                elif c == '"':
                    in_str = False
            else:
                if c == '"':
                    in_str = True
                elif c == open_ch:
                    depth += 1
                elif c == close_ch:
                    depth -= 1
                    if depth == 0:
                        out.append((i, j, s[i : j + 1]))
                        break
            j += 1
        i += 1
    return out


def _extract_json_blob(
    s: str,
    *,
    prefer_object: bool = False,
    required_keys: tuple[str, ...] = (),
) -> str | None:
    """从噪声文本里提取第一个**可解析**的平衡 JSON 片段（原 H-12 逻辑）。

    prefer_object=True（schema 期望 dict）时优先含全部 required_keys 的对象。
    """
    candidates = _scan_balanced_blobs(s)
    if not candidates:
        return None
    candidates.sort(key=lambda t: (t[0], t[1] - t[0]))
    parsed_cands: list[tuple[int, int, str, Any]] = []
    for start, end, blob in candidates:
        try:
            obj = json.loads(blob)
        except (json.JSONDecodeError, ValueError):
            continue
        parsed_cands.append((start, end, blob, obj))
    if not parsed_cands:
        return None
    if prefer_object:
        objs = [c for c in parsed_cands if isinstance(c[3], dict)]
        if required_keys:
            full = [c for c in objs if all(k in c[3] for k in required_keys)]
            if full:
                return full[0][2]
        if objs:
            return objs[0][2]
    return parsed_cands[0][2]


def _single_list_field(schema_cls: type) -> tuple[str, type] | None:
    """schema 是『唯一一个 list[BaseModel] 字段』的包裹 schema（含 Optional）→
    (字段名, item 类)；其余形状（多字段 / 非 list / 标量 list）不适用抢救。"""
    from typing import get_origin, get_args, Union
    hits: list[tuple[str, type]] = []
    for fname, fi in schema_cls.model_fields.items():
        ann = fi.annotation
        # Optional[list[X]] → 取 list[X]
        if get_origin(ann) is Union:
            inner = [a for a in get_args(ann) if get_origin(a) is list]
            ann = inner[0] if len(inner) == 1 else ann
        if get_origin(ann) is list:
            args = get_args(ann)
            if args and isinstance(args[0], type) and issubclass(args[0], BaseModel):
                hits.append((fname, args[0]))
    return hits[0] if len(hits) == 1 else None


def _validate_item_lenient(item_cls: type, item: dict) -> Any | None:
    """单条校验；失败时若 item 自身也是『单 list 字段』schema（如对白批里
    某章的 dialogues），先对子列表逐条抢救再重试整条。返回 model 或 None。"""
    try:
        return item_cls.model_validate(item)
    except ValidationError:
        pass
    fld = _single_list_field(item_cls)
    if not fld:
        return None
    field_name, sub_cls = fld
    raw = item.get(field_name)
    if not isinstance(raw, list) or not raw:
        return None
    kept: list[Any] = []
    for x in raw:
        if isinstance(x, dict):
            m = _validate_item_lenient(sub_cls, x)
            if m is not None:
                kept.append(m.model_dump())
    # 多数子条目合法才救这条（1/40 合法 ≈ 垃圾响应，交给上层重试）
    if not kept or len(kept) * 2 < len(raw):
        return None
    try:
        return item_cls.model_validate({**item, field_name: kept})
    except ValidationError:
        return None


def _validate_or_salvage(
    schema_cls: type, parsed: Any
) -> tuple[Any, int, int, bool]:
    """校验 + 抢救。返回 (model, kept_n, dropped_n, shape_fixed)。

    - 正常校验通过：(model, 0, 0, False)
    - S1 形状归一化后通过：(model, 0, 0, True) —— 零数据损失
    - S2 逐条丢弃后通过：(model, kept, dropped, ...) —— 部分数据损失
    - 全部失败：抛出原 ValidationError（照旧走重试）
    """
    try:
        return schema_cls.model_validate(parsed), 0, 0, False
    except ValidationError as outer:
        fld = _single_list_field(schema_cls)
        if not fld:
            raise
        field_name, item_cls = fld
        # ---- S1 形状归一化（裸数组 / 键名不对 / dict 包 list）----
        parsed2 = parsed
        if isinstance(parsed, list):
            parsed2 = {field_name: parsed}
        elif isinstance(parsed, dict):
            if field_name not in parsed:
                lists = {k: v for k, v in parsed.items() if isinstance(v, list)}
                if len(lists) == 1:
                    parsed2 = {field_name: next(iter(lists.values()))}
            elif isinstance(parsed.get(field_name), dict):
                inner_lists = [
                    v for v in parsed[field_name].values() if isinstance(v, list)
                ]
                if len(inner_lists) == 1:
                    parsed2 = {field_name: inner_lists[0]}
        if parsed2 is not parsed:
            try:
                return schema_cls.model_validate(parsed2), 0, 0, True
            except ValidationError:
                pass
        # ---- S2 逐条丢弃（嵌套递归）----
        items = parsed2.get(field_name) if isinstance(parsed2, dict) else None
        if not isinstance(items, list) or not items:
            raise outer
        kept: list[Any] = []
        dropped = 0
        for it in items:
            if isinstance(it, dict):
                m = _validate_item_lenient(item_cls, it)
                if m is not None:
                    kept.append(m.model_dump())
                    continue
            dropped += 1
        # 保留 ≥50% 才算抢救成功
        if kept and len(kept) * 2 >= len(items):
            model = schema_cls.model_validate({**parsed2, field_name: kept})
            return model, len(kept), dropped, parsed2 is not parsed
        raise outer


def _salvage_from_unparseable(
    schema_cls: type, s: str
) -> tuple[Any, int] | None:
    """S3：整体 JSON 解析失败（截断 / 夹杂垃圾）时的兜底抢救。

    把响应里所有括号平衡的片段逐个按 item 校验，能过的凑成一个合法响应。
    截断的尾巴条目括号不平衡，天然不会入选（自动丢弃）。
    返回 (model, kept_n) 或 None。
    """
    fld = _single_list_field(schema_cls)
    if not fld:
        return None
    field_name, item_cls = fld
    kept: list[Any] = []
    for _start, _end, blob in _scan_balanced_blobs(s):
        try:
            obj = json.loads(blob)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(obj, dict):
            continue
        m = _validate_item_lenient(item_cls, obj)
        if m is not None:
            kept.append(m.model_dump())
    if not kept:
        return None
    try:
        return schema_cls.model_validate({field_name: kept}), len(kept)
    except ValidationError:
        return None


def _strip_thinking_tags(text: str) -> str:
    """剥离 thinking / RichMediaReference 等非正文内容块（chat_text 用）。"""
    import re as _re

    if not text:
        return text
    for _open, _close in (
        (r"<think\b[^>]*>", r"</think\s*>"),
        (r"<thinking\b[^>]*>", r"</thinking\s*>"),
        (r"<RichMediaReference\b[^>]*>", r"</RichMediaReference\s*>"),
    ):
        text = _re.sub(f"{_open}.*?{_close}", "", text, flags=_re.DOTALL | _re.IGNORECASE)
    text = _re.sub(
        r"</?(?:t(?:hink|hinking)|RichMediaReference)\b[^>]*>",
        "",
        text,
        flags=_re.IGNORECASE,
    )
    return text.strip()


class MiniMaxLLMProvider(BaseLLMProvider):
    name = "minimax"

    def __init__(self, api_key: str | None = None, base_url: str | None = None,
                 model_pro: str | None = None, model_fast: str | None = None,
                 extra_headers: dict[str, str] | None = None):
        # 支持任意激活厂商的 OpenAI 兼容 LLM（minimax / magpie / 其他自定义）。
        from ....core.config import get_active_llm_provider, get_active
        prov = get_active_llm_provider()
        _, active_mid, _ = get_active("llm")
        self.provider_id = "minimax"
        self.thinking_enabled = False
        if prov and prov.get("api_key"):
            self.provider_id = str(prov.get("id") or "minimax")
            self.api_key = api_key or prov["api_key"]
            self.base_url = (base_url or prov.get("base_url") or settings.LLM_BASE_URL).rstrip("/")
            single = active_mid or settings.ACTIVE_LLM_MODEL or "MiniMax-M3"
            self.extra_headers = dict(prov.get("extra_headers") or {})
            # 思考模式开关：读激活模型条目上的 thinking（默认关闭）
            mid_to_find = active_mid or settings.ACTIVE_LLM_MODEL
            mentry = next(
                (m for m in (prov.get("models") or []) if m.get("id") == mid_to_find), {}
            ) or {}
            self.thinking_enabled = bool(mentry.get("thinking", False))
        else:
            self.api_key = api_key or settings.LLM_API_KEY
            self.base_url = (base_url or settings.LLM_BASE_URL).rstrip("/")
            # 兜底：.env LLM_MODEL_PRO / LLM_MODEL_FAST；用户已确认 fast/pro 合并
            single = active_mid or settings.ACTIVE_LLM_MODEL or settings.LLM_MODEL_PRO or "MiniMax-M3"
            self.extra_headers = dict(extra_headers or {})
            self.thinking_enabled = False
        self.model_pro = single
        self.model_fast = single
        self.timeout = httpx.Timeout(
            connect=settings.LLM_TIMEOUT,
            read=settings.LLM_TIMEOUT,
            write=settings.LLM_TIMEOUT,
            pool=settings.LLM_TIMEOUT,
        )

    async def chat_structured(
        self,
        prompt: str,
        output_schema: Type[T],
        *,
        system_prompt: Optional[str] = None,
        temperature: float = 0.2,
        max_tokens: int = 8000,
        use_fast_model: bool = False,
        max_retries: int = 3,
        usage_sink: Optional[Callable[[LLMUsage], None]] = None,
        model: Optional[str] = None,
    ) -> T:
        import time as _time
        # H-22 熔断快速失败：402 配额窗口内的调用不发 HTTP、瞬间失败。
        # 静默（debug 级）—— 熔断打开时已记过一次 WARNING，此后每次调用
        # 再记只会回到"刷屏"老路（383 章书 = 数千次调用 × 日志行）。
        if time.monotonic() < _quota_blocked_until:
            raise LLMQuotaExhaustedError(
                "LLM 配额已耗尽（HTTP 402 熔断中，本周期内调用直接快速失败）。"
                "请等待配额周期重置后重试；已完成部分有 checkpoint，重跑将断点续跑。"
            )
        model = model or (self.model_fast if use_fast_model else self.model_pro)
        sys_prompt = (
            system_prompt
            or "你是一个专业的中文 AI 助手，严格按照 JSON Schema 返回结构化结果，只输出 JSON，不要任何额外文字或 markdown。"
        )
        schema_name = output_schema.__name__
        schema_dict = output_schema.model_json_schema()
        # schema 是否期望"对象"顶层：决定 JSON 兜底提取时优先选 { } 而不是 [ ]
        expect_object = schema_dict.get("type") == "object"
        required_keys = tuple(schema_dict.get("required") or ())
        # 非 MiniMax 的 OpenAI 兼容网关（如 magpie）：用 json_object 模式，必须把 schema
        # 明确写进 system prompt，否则模型不知道字段。
        if self.provider_id != "minimax":
            try:
                sys_prompt = (
                    sys_prompt
                    + "\n必须只返回**一个**符合此 JSON Schema 的 JSON 对象（不要 markdown/代码块/解释）：\n"
                    + json.dumps(schema_dict, ensure_ascii=False)
                )
            except Exception:
                pass
        prompt_chars = len(prompt) + len(sys_prompt)
        # W197：若当前协程带图片（chat_structured_with_images），user 消息改用多模态
        # content 数组；纯文本调用保持原来的字符串，请求体零变化。
        image_parts = _image_parts_ctx.get() or ()

        def _user_content(hint: str):
            text = prompt + hint
            if not image_parts:
                return text
            return [{"type": "text", "text": text}, *image_parts]

        total_start = _time.perf_counter()
        # H-19 日志降噪：逐调用 start/ok 降为 DEBUG —— 大书 prepare 期间
        # 数千次 LLM 调用 × 2 行 INFO 是 app.log 刷屏主因（383 章实测仅
        # [LLM] 前缀就 2000+ 行）。阶段级汇总（polish/dialogue done 等）仍
        # 在 INFO；排查单次调用时切 LOG_LEVEL=DEBUG 全量回来。
        logger.debug(
            f"[LLM] start model={model} schema={schema_name} "
            f"prompt_chars={prompt_chars} max_tokens={max_tokens} retries={max_retries} "
            f"concurrency={settings.LLM_MAX_CONCURRENCY}"
        )

        last_err: Optional[Exception] = None
        # thinking 循环检测：M2.x 的 thinking 可能陷入重复循环耗尽 max_tokens，
        # 导致 content 为空。检测到后重试时切换到 M3（可真正关闭 thinking）。
        thinking_loop_detected = False
        # 重试时的"格式纠正"提示：schema 校验失败 ≠ 模型不会做题，而是输出形状错了
        # （实测 M3 会把内层数组当整个答案返回）。只在原 prompt 后追加说明，不改动原 prompt。
        attempt_hint = ""
        for attempt in range(1, max_retries + 1):
            t0 = _time.perf_counter()
            req_id: Optional[str] = None
            http_status: Optional[int] = None
            is_rate_limited = False
            token_plan_limited = False
            # 失败诊断用（FAIL 日志需要看到"响应是否被截断/token 用量/原始片段"）
            finish_reason: Optional[str] = None
            # W188：必须在请求前初始化——HTTP 层失败时 except 分支会读它们记账，
            # 否则 UnboundLocalError 会把真实错误盖掉。
            prompt_tokens: Optional[int] = None
            completion_tokens: Optional[int] = None
            total_tokens: Optional[int] = None
            resp_chars = 0
            fail_preview = ""
            # 检测到 thinking 循环时，重试切换到 M3（可真正关闭 thinking，不会循环）
            use_model = self.model_pro if thinking_loop_detected else model
            use_reasoning_split = not thinking_loop_detected
            # 组装请求体：MiniMax 用 json_schema + thinking/reasoning_split 控制；
            # 其它 OpenAI 兼容网关（如 magpie）用 json_object + thinking 关闭开关。
            req_json = {
                "model": use_model,
                "temperature": min(temperature + (attempt - 1) * 0.1, 1.0),
                "max_tokens": max_tokens,
                "messages": [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": _user_content(attempt_hint)},
                ],
            }
            if self.provider_id == "minimax":
                req_json["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {"name": schema_name, "schema": schema_dict, "strict": False},
                }
                # thinking 控制：默认关闭（不开启思考）；仅当开关打开时保留 adaptive。
                if not self.thinking_enabled:
                    req_json["thinking"] = {"type": "disabled"}
                req_json["reasoning_split"] = use_reasoning_split
            else:
                req_json["response_format"] = {"type": "json_object"}
                # 思考模式开关：关闭时发 thinking:{"type":"disabled"}。
                # 实测 magpie 网关不认 enable_thinking=false（仍会思考并把 <think> 泄进正文
                # → 非法 JSON）；thinking:{type:disabled} 对 magpie 各上游(minimax/deepseek/官方组)
                # 通用生效。开启思考时不发该字段，保留模型默认推理。
                if not self.thinking_enabled:
                    req_json["thinking"] = {"type": "disabled"}
            try:
                # 关键：在 semaphore 内发请求，限流同时并发的 HTTP 调用数
                # 业务层 asyncio.gather 多个 LLM 调用时，这里会强制排队
                async with _get_llm_sem():
                    async with httpx.AsyncClient(timeout=self.timeout) as client:
                        resp = await client.post(
                            f"{self.base_url}/chat/completions",
                            headers={
                                "Authorization": f"Bearer {self.api_key}",
                                "Content-Type": "application/json",
                            },
                            json=req_json,
                        )
                    http_status = resp.status_code
                    req_id = (
                        resp.headers.get("x-request-id")
                        or resp.headers.get("X-Request-Id")
                        or None
                    )
                    body_preview = resp.text[:500]
                    if resp.status_code >= 400:
                        # 尝试从 body 里提取供应商 request_id
                        try:
                            err_data = resp.json()
                            req_id = err_data.get("request_id") or req_id
                            err_obj = err_data.get("error") or {}
                            base_resp = err_data.get("base_resp") or {}
                            err_msg = (
                                err_obj.get("message")
                                or err_obj.get("status_msg")
                                or base_resp.get("status_msg")
                                or body_preview
                            )
                            err_code = (
                                err_obj.get("code") or err_obj.get("status_code")
                                or base_resp.get("status_code")
                            )
                            if err_code is not None:
                                err_msg = f"{err_msg} ({err_code})"
                        except Exception:
                            err_msg = body_preview
                        # 429 速率限制：普通 429 走指数退避；MiniMax 2062 是
                        # **Token Plan 速率/并发限制（不是额度耗尽）** → 动态降并发 +
                        # 退避重试，绝不能熔断 5h 或中止流程。
                        if resp.status_code == 429:
                            if _is_token_plan_rate_limit(resp.status_code, err_msg):
                                _reduce_rate_cap()
                                token_plan_limited = True
                                logger.warning(
                                    f"[LLM] Token Plan 速率限制（model={model}，非配额耗尽）："
                                    f"动态降并发为 {_effective_llm_concurrency()} 并退避重试。"
                                    f"err={err_msg}"
                                )
                            is_rate_limited = True
                        # H-22 402 配额耗尽：**不重试**（周期内重试必然再 402，
                        # 只会刷日志），打开熔断让窗口内后续调用零成本快速失败。
                        # 与 429 的本质区别：429 是瞬时限速（退避几秒就恢复），
                        # 402 是计费额度（要等周期重置）。
                        if resp.status_code == 402:
                            _open_quota_breaker()
                            logger.warning(
                                f"[LLM] 402 配额已耗尽（model={model}）："
                                f"熔断 {_quota_breaker_secs()}s 内所有调用快速失败，不发 HTTP。"
                                f"err={err_msg}"
                            )
                            raise LLMQuotaExhaustedError(
                                f"LLM HTTP 402: {err_msg}"
                            )
                        # H-24 422 内容审核拒绝：**不重试**（input 敏感是确定性
                        # 的——同一段原文重发必然再 422；实测 383 章剑来：4 个润色
                        # 章 × 3 次重试全 422、角色切片 17 × 3 次全 422，白白多烧
                        # 2 次 50k 字符级调用）。业务层按「该片段跳过」处理。
                        if resp.status_code == 422:
                            logger.warning(
                                f"[LLM] 422 内容审核拒绝（model={model} schema={schema_name} "
                                f"prompt_chars={prompt_chars}）：不重试，该片段按跳过处理。"
                                f"err={err_msg}"
                            )
                            raise LLMContentRejectedError(
                                f"LLM HTTP 422: {err_msg}"
                            )
                        # W197：带图请求被 400/415 拒绝且报错提到 image/vision → 明确归类，
                        # 让调用方拿到错误码而不是当普通网络/参数错误重试。
                        if image_parts and resp.status_code in (400, 415) and any(
                            k in str(err_msg).lower() for k in _IMAGE_REJECT_HINTS
                        ):
                            raise LLMImageUnsupportedError(
                                f"模型 {use_model} 不接受图片输入（HTTP {resp.status_code}）："
                                f"{err_msg}",
                                model=use_model,
                            )
                        raise RuntimeError(
                            f"LLM HTTP {resp.status_code}: {err_msg}"
                        )
                    data = resp.json()
                    # 同样从响应体提取 request_id（优先级更高）
                    req_id = data.get("request_id") or req_id
                    usage = data.get("usage") or {}
                    prompt_tokens = usage.get("prompt_tokens")
                    completion_tokens = usage.get("completion_tokens")
                    total_tokens = usage.get("total_tokens")
                    msg_obj = data.get("choices", [{}])[0].get("message", {})
                    finish_reason = data.get("choices", [{}])[0].get("finish_reason")
                    raw_content = msg_obj.get("content", "") or ""
                    content = raw_content
                    resp_chars = len(content)
                    fail_preview = content[:200]
                    if not content.strip():
                        # thinking 循环检测：finish_reason='length' + content 空 +
                        # reasoning_content 有内容 → M2.x thinking 陷入重复循环耗尽 token
                        # 标记后重试切换到 M3（可真正关闭 thinking）
                        reasoning_present = bool(msg_obj.get("reasoning_content"))
                        if finish_reason == "length" and reasoning_present:
                            # 空正文 + length + 有 reasoning：同样是截断（思考吃光预算），
                            # 交给调用方升档，而不是当普通 ValueError 重试。
                            thinking_loop_detected = True
                            raise LLMTruncatedError(
                                max_tokens=int(max_tokens), resp_chars=int(resp_chars),
                                tokens_in=int(prompt_tokens or 0),
                                tokens_out=int(completion_tokens or 0),
                                model=use_model,
                            )
                        raise ValueError(f"Empty LLM response: {data}")

                    import re as _re

                    # 1) 剥离 thinking / RichMediaReference 等非 JSON 内容块
                    #    MiniMax M2.x/M3 即便请求里关了 thinking，仍可能把"思考过程"
                    #    塞进 content：表现为 …、<thinking>…</thinking>
                    #    或 <RichMediaReference>…</RichMediaReference>（M2.7-highspeed
                    #    实测会把 prompt 复述包进 RichMediaReference），导致 JSON 解析失败。
                    #    统一成对剥离 + 残留孤立标签清理；支持大小写、跨多行、多次出现。
                    _LONE_TAG_RE = _re.compile(
                        r"</?(?:t(?:hink|hinking)|RichMediaReference)\b[^>]*>",
                        flags=_re.IGNORECASE,
                    )
                    # 先暴力把成对标签块整体去掉（含跨多行）
                    for _open, _close in (
                        (r"<think\b[^>]*>", r"</think\s*>"),
                        (r"<thinking\b[^>]*>", r"</thinking\s*>"),
                        (r"<RichMediaReference\b[^>]*>", r"</RichMediaReference\s*>"),
                    ):
                        _p = _re.compile(
                            f"{_open}.*?{_close}",
                            flags=_re.DOTALL | _re.IGNORECASE,
                        )
                        content = _p.sub("", content)
                    # 再清掉任何残留的孤立标签（比如缺右标签的脏响应）
                    content = _LONE_TAG_RE.sub("", content)
                    stripped = content.strip()

                    # 2) 若剥离后为空，尝试 reasoning_content 字段
                    if not stripped:
                        reasoning = msg_obj.get("reasoning_content")
                        if reasoning:
                            stripped = reasoning.strip()

                    if not stripped:
                        # 诊断盲点：打印原始 content（剥离前），便于看 LLM 实际返回了什么
                        raise ValueError(
                            f"LLM 响应仅含 thinking 无有效内容 "
                            f"(resp_chars={resp_chars} reasoning_present={bool(msg_obj.get('reasoning_content'))}): "
                            f"{raw_content[:500]}"
                        )

                    # 3) 去掉 markdown 代码块包裹
                    if stripped.startswith("```"):
                        stripped = stripped.strip("`")
                        if stripped.lower().startswith("json"):
                            stripped = stripped[4:]
                        stripped = stripped.strip()

                    # （_extract_json_blob 已上移为模块级函数，H-24 抢救层复用其扫描）

                    # W188：finish_reason=length = 输出被 max_tokens 截断。即使这一条
                    # 碰巧还能解析，也按截断处理（截断的 JSON 常"合法但缺尾部字段"，
                    # 如 OutlineResult 缺 outline）；抛专用异常让调用方升档重试。
                    if str(finish_reason or "").lower() == "length":
                        raise LLMTruncatedError(
                            max_tokens=int(max_tokens), resp_chars=int(resp_chars),
                            tokens_in=int(prompt_tokens or 0),
                            tokens_out=int(completion_tokens or 0),
                            model=use_model,
                        )

                    # 4) 尝试解析 JSON
                    parsed: Any = None
                    parse_err: Exception | None = None
                    try:
                        parsed = json.loads(stripped)
                    except json.JSONDecodeError as _je:
                        parse_err = _je

                    # 4b) schema 期望对象、但拿到的是数组/标量（模型把内层数组当答案，
                    #     或响应不完整后被兜底捞到内层数组）→ 重新扫描，优先取"含全部
                    #     必填字段的对象"，避免把形状错误拖到 model_validate 才暴露。
                    if expect_object and not isinstance(parsed, dict):
                        _blob = _extract_json_blob(
                            stripped,
                            prefer_object=True,
                            required_keys=required_keys,
                        )
                        if _blob is not None:
                            try:
                                _cand = json.loads(_blob)
                            except json.JSONDecodeError:
                                _cand = None
                            if isinstance(_cand, dict):
                                parsed = _cand
                                parse_err = None

                    # 5) fallback：用平衡括号扫描提取真实 JSON 块
                    if parsed is None:
                        blob = _extract_json_blob(stripped)
                        if blob is None:
                            # H-24 S3：整体不可解析（截断/夹杂垃圾）→ 把所有平衡
                            # 片段逐条按 item 抢救。语音指令批撞 8k token 上限被
                            # 截断时，这里能保住截断点之前的全部完整条目（旧实现
                            # 整批作废 × 重试 3 次全废，137k 字符 prompt 级浪费）。
                            _sv = _salvage_from_unparseable(output_schema, stripped)
                            if _sv is not None:
                                _model, _kept_n = _sv
                                logger.warning(
                                    f"[LLM] salvage schema={schema_name} "
                                    f"kept={_kept_n} items（响应整体不可解析，已按完整条目抢救，"
                                    f"截断的尾巴条目丢弃）"
                                )
                                if usage_sink is not None:
                                    try:
                                        usage_sink(LLMUsage(
                                            tokens_in=int(prompt_tokens or 0),
                                            tokens_out=int(completion_tokens or 0),
                                            model=use_model,
                                        ))
                                    except Exception:
                                        pass
                                return _model
                            logger.error(
                                f"[LLM] JSON parse failed, raw content (first 1000 chars): {raw_content[:1000]}"
                            )
                            if parse_err is not None:
                                raise parse_err
                            raise ValueError(
                                f"LLM 响应中未找到可解析的 JSON: {stripped[:300]}"
                            )
                        try:
                            parsed = json.loads(blob)
                        except json.JSONDecodeError:
                            logger.error(
                                f"[LLM] JSON parse failed after blob extraction, "
                                f"raw content (first 1000 chars): {raw_content[:1000]}"
                            )
                            raise

                    # H-24：校验 + 抢救（S1 形状归一化 / S2 逐条丢弃）。
                    # 旧实现整体校验失败 → 整批作废 → 全量重试：对白批 200k 字符
                    # prompt × 多轮重试，606~1188 条校验错里多数只是个别条目
                    # 缺字段，全部章节陪葬。partial > total loss。
                    validated, _kept_n, _dropped_n, _shape_fixed = (
                        _validate_or_salvage(output_schema, parsed)
                    )
                    if _shape_fixed or _dropped_n:
                        _why = (
                            f"dropped={_dropped_n} 条非法条目已丢弃，kept={_kept_n}"
                            if _dropped_n
                            else "响应形状已归一化（裸数组/键名偏差），零损失"
                        )
                        logger.warning(
                            f"[LLM] salvage schema={schema_name} "
                            f"kept={_kept_n}/{_kept_n + _dropped_n}（{_why}，"
                            f"避免整批作废全量重试）"
                        )
                    elapsed = _time.perf_counter() - t0
                    total_elapsed = _time.perf_counter() - total_start
                    tok_str = (
                        f"tok_p={prompt_tokens} tok_c={completion_tokens} tok_t={total_tokens}"
                        if total_tokens is not None else "tok=N/A"
                    )
                    logger.debug(
                        f"[LLM] ok model={use_model} schema={schema_name} attempt={attempt}/{max_retries} "
                        f"req_id={req_id} status={http_status} {tok_str} "
                        f"resp_chars={resp_chars} this_ms={int(elapsed*1000)} total_ms={int(total_elapsed*1000)}"
                    )
                    _note_llm_success()
                    if usage_sink is not None:
                        try:
                            usage_sink(LLMUsage(
                                tokens_in=int(prompt_tokens or 0),
                                tokens_out=int(completion_tokens or 0),
                                model=use_model,
                            ))
                        except Exception:
                            pass
                    return validated
            except LLMTruncatedError as e:
                # W188：截断是「上限不够」而非形状错误 → 本层不重试，交给调用方升档。
                # 但这次调用**已经花了 token**，必须回传给上层记账（失败也要落账）。
                _ut = int(prompt_tokens or 0)
                _ct = int(getattr(e, "tokens_out", 0) or completion_tokens or 0)
                if usage_sink is not None:
                    try:
                        usage_sink(LLMUsage(tokens_in=_ut, tokens_out=_ct, model=use_model))
                    except Exception:
                        pass
                logger.error(
                    "[LLM] TRUNCATED model=%s schema=%s attempt=%d/%d req_id=%s "
                    "finish_reason=length max_tokens=%d tok_p=%d tok_c=%d resp_chars=%d "
                    "→ 调用方应升档重试",
                    use_model, schema_name, attempt, max_retries, req_id,
                    int(max_tokens), _ut, _ct, int(resp_chars),
                )
                raise
            except (LLMQuotaExhaustedError, LLMContentRejectedError,
                    LLMImageUnsupportedError):
                # H-22：配额耗尽 / H-24：内容审核拒绝 / W197：模型不支持图片
                # —— 都直接穿透：确定性失败，重试无用。
                # （窗口内必然再 402 / 同一段原文必然再 422）、不退避、不进
                # FAIL/exhausted 日志（上面对应分支已各记过一行）
                raise
            except (json.JSONDecodeError, ValidationError, ValueError, RuntimeError, httpx.HTTPError) as e:
                last_err = e
                elapsed = _time.perf_counter() - t0
                is_last = attempt == max_retries
                lvl = logging.ERROR if is_last else logging.WARNING
                # H-12 日志降噪：ValidationError 的 str(e) 可达数千行
                # （app.log 实测 142 errors × 3 行 = 426 行/条），只打前 2 条 + 总数
                if usage_sink is not None and (prompt_tokens is not None
                                               or completion_tokens is not None):
                    try:
                        usage_sink(LLMUsage(
                            tokens_in=int(prompt_tokens or 0),
                            tokens_out=int(completion_tokens or 0),
                            model=use_model,
                        ))
                    except Exception:
                        pass
                if isinstance(e, ValidationError):
                    errs = e.errors()
                    head = "; ".join(
                        f"{'.'.join(str(x) for x in er.get('loc', ()))}: {er.get('msg')}"
                        for er in errs[:2]
                    )
                    detail = f"{len(errs)} validation errors, head=[{head}]"
                else:
                    detail = f"{type(e).__name__}: {e}"
                msg = (
                    f"[LLM] FAIL model={use_model} schema={schema_name} attempt={attempt}/{max_retries} "
                    f"req_id={req_id} status={http_status} this_ms={int(elapsed*1000)} "
                    f"finish_reason={finish_reason} tok_c={completion_tokens} resp_chars={resp_chars} "
                    f"{detail}"
                )
                logger.log(lvl, msg, exc_info=is_last)
                if attempt < max_retries:
                    # 形状类失败（不是模型不会做题，而是输出形状不对）→ 下次重试追加纠偏说明，
                    # 而不是只把 temperature +0.1 后原样重发（那是碰运气）。
                    if isinstance(e, ValidationError):
                        attempt_hint = (
                            "\n\n【格式纠正】上一次的返回不符合要求：它必须是**一个**以 { 开始、"
                            f"以 }} 结束的完整 JSON 对象（schema={schema_name}），必须包含字段："
                            f"{', '.join(required_keys) or '（见 schema）'}。"
                            "不要返回数组，不要只返回某个字段的内容，"
                            "不要输出解释文字、markdown 或代码块。"
                        )
                    elif isinstance(e, json.JSONDecodeError):
                        attempt_hint = (
                            "\n\n【格式纠正】上一次的返回不是合法 JSON。请只输出**一个**完整 JSON "
                            f"对象（以 {{ 开始、以 }} 结束），必须包含字段："
                            f"{', '.join(required_keys) or '（见 schema）'}，"
                            "不要输出解释文字、markdown 或代码块。"
                        )
                    if is_rate_limited:
                        # 429 速率限制：指数退避（2s / 4s / 8s ...）
                        # Token Plan(2062) 用更长退避（8/16/32…上限 60s），给并发退出留时间
                        if token_plan_limited:
                            backoff = min(60.0, 8.0 * (2 ** (attempt - 1)))
                        else:
                            backoff = 2.0 * (2 ** (attempt - 1))
                        logger.warning(
                            f"[LLM] {'Token Plan 速率限制' if token_plan_limited else '429 rate-limited'}, "
                            f"backing off {backoff}s before retry "
                            f"(attempt={attempt}/{max_retries})"
                        )
                        await asyncio.sleep(backoff)
                    else:
                        # 其他错误：保持原有 1s/2s/3s 退避
                        await asyncio.sleep(1.0 * attempt)
        total_elapsed = _time.perf_counter() - total_start
        logger.error(
            f"[LLM] all {max_retries} attempts exhausted model={use_model} schema={schema_name} "
            f"prompt_chars={prompt_chars} total_ms={int(total_elapsed*1000)}"
        )
        assert last_err is not None
        raise last_err

    async def chat_structured_with_images(
        self,
        prompt: str,
        images: list[str],
        output_schema: Type[T],
        *,
        system_prompt: Optional[str] = None,
        temperature: float = 0.2,
        max_tokens: int = 4000,
        max_retries: int = 3,
        usage_sink: Optional[Callable[[LLMUsage], None]] = None,
        model: Optional[str] = None,
    ) -> T:
        """W197：图片 + 文本 → 结构化结果。

        - 图片走 OpenAI 兼容多模态消息：`content: [{type:"text"...},
          {type:"image_url", image_url:{url:"data:image/png;base64,..."}}]`；
        - 图片先压到长边 ≤768 再转 base64（`ai.vision.build_image_parts`），1–2 张；
        - 超时/重试/结构化解析全部复用 `chat_structured`；
        - 模型明确不支持图片（配置声明或网关 400 拒绝）→ `LLMImageUnsupportedError`
          （`code="llm_image_unsupported"`），与网络/解析错误可区分。
        """
        from ...vision import build_image_parts

        target_model = model or self.model_pro
        if image_input_capability(target_model) is False:
            raise LLMImageUnsupportedError(
                f"模型 {target_model} 不支持图片输入：请改用多模态模型，"
                "或在厂商模型条目上把 vision 设为 true",
                model=target_model,
            )
        parts = build_image_parts(images)
        token = _image_parts_ctx.set(tuple(parts))
        try:
            return await self.chat_structured(
                prompt, output_schema,
                system_prompt=system_prompt,
                temperature=temperature,
                max_tokens=max_tokens,
                max_retries=max_retries,
                usage_sink=usage_sink,
                model=target_model,
            )
        finally:
            _image_parts_ctx.reset(token)

    async def chat_text(
        self,
        prompt: str,
        *,
        system_prompt: Optional[str] = None,
        temperature: float = 0.8,
        max_tokens: int = 4000,
        model: Optional[str] = None,
        max_retries: int = 3,
        usage_sink: Optional[Callable[[LLMUsage], None]] = None,
    ) -> LLMTextResult:
        """纯文本生成（不要求 JSON）。用于章节正文。

        复用 chat_structured 的并发限流、402 熔断、422 跳过、429/2062 退避策略；
        但直接返回文本 + 用量，不做 JSON 解析（从根上避免「正文进 JSON」的引号故障）。
        """
        if time.monotonic() < _quota_blocked_until:
            raise LLMQuotaExhaustedError(
                "LLM 配额已耗尽（HTTP 402 熔断中，本周期内调用直接快速失败）。"
                "请等待配额周期重置后重试；已完成部分有 checkpoint，重跑将断点续跑。"
            )
        model_name = model or self.model_pro
        sys_prompt = system_prompt or (
            "你是一位专业的中文小说作家。直接输出正文，"
            "不要输出解释、前言、markdown 代码块或 JSON。"
        )
        last_err: Optional[Exception] = None
        for attempt in range(1, max_retries + 1):
            is_rate_limited = False
            token_plan_limited = False
            prompt_tokens: Optional[int] = None
            completion_tokens: Optional[int] = None
            finish_reason: Optional[str] = None
            req_json = {
                "model": model_name,
                "temperature": min(max(temperature, 0.0), 1.0),
                "max_tokens": max_tokens,
                "messages": [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": prompt},
                ],
            }
            if self.provider_id == "minimax":
                req_json["reasoning_split"] = True
            if not self.thinking_enabled:
                req_json["thinking"] = {"type": "disabled"}
            try:
                async with _get_llm_sem():
                    async with httpx.AsyncClient(timeout=self.timeout) as client:
                        resp = await client.post(
                            f"{self.base_url}/chat/completions",
                            headers={
                                "Authorization": f"Bearer {self.api_key}",
                                "Content-Type": "application/json",
                            },
                            json=req_json,
                        )
                if resp.status_code >= 400:
                    body_preview = resp.text[:500]
                    try:
                        err_data = resp.json()
                        err_obj = err_data.get("error") or {}
                        base_resp = err_data.get("base_resp") or {}
                        err_msg = (
                            err_obj.get("message")
                            or err_obj.get("status_msg")
                            or base_resp.get("status_msg")
                            or body_preview
                        )
                        err_code = err_obj.get("code") or base_resp.get("status_code")
                        if err_code is not None:
                            err_msg = f"{err_msg} ({err_code})"
                    except Exception:
                        err_msg = body_preview
                    if resp.status_code == 402:
                        _open_quota_breaker()
                        logger.warning(
                            f"[LLM/text] 402 配额耗尽：熔断 {_quota_breaker_secs()}s。err={err_msg}"
                        )
                        raise LLMQuotaExhaustedError(f"LLM HTTP 402: {err_msg}")
                    if resp.status_code == 422:
                        logger.warning(f"[LLM/text] 422 内容审核拒绝：不重试。err={err_msg}")
                        raise LLMContentRejectedError(f"LLM HTTP 422: {err_msg}")
                    if resp.status_code == 429:
                        if _is_token_plan_rate_limit(429, err_msg):
                            _reduce_rate_cap()
                            token_plan_limited = True
                        is_rate_limited = True
                        raise RuntimeError(f"LLM HTTP 429: {err_msg}")
                    raise RuntimeError(f"LLM HTTP {resp.status_code}: {err_msg}")
                data = resp.json()
                usage = data.get("usage") or {}
                prompt_tokens = usage.get("prompt_tokens")
                completion_tokens = usage.get("completion_tokens")
                choice = (data.get("choices") or [{}])[0]
                msg_obj = choice.get("message", {}) or {}
                finish_reason = choice.get("finish_reason")
                content = msg_obj.get("content", "") or ""
                content = _strip_thinking_tags(content)
                if not content.strip():
                    reasoning = msg_obj.get("reasoning_content")
                    if reasoning:
                        content = reasoning.strip()
                if not content.strip():
                    raise ValueError("Empty LLM text response")
                usage_obj = LLMUsage(
                    tokens_in=int(prompt_tokens or 0),
                    tokens_out=int(completion_tokens or 0),
                    model=model_name,
                )
                if usage_sink is not None:
                    try:
                        usage_sink(usage_obj)
                    except Exception:
                        pass
                _note_llm_success()
                return LLMTextResult(text=content, usage=usage_obj, finish_reason=finish_reason)
            except (LLMQuotaExhaustedError, LLMContentRejectedError):
                raise
            except (ValueError, RuntimeError, httpx.HTTPError, json.JSONDecodeError) as e:
                last_err = e
                if attempt < max_retries:
                    if is_rate_limited:
                        if token_plan_limited:
                            backoff = min(60.0, 8.0 * (2 ** (attempt - 1)))
                        else:
                            backoff = 2.0 * (2 ** (attempt - 1))
                        await asyncio.sleep(backoff)
                    else:
                        await asyncio.sleep(1.0 * attempt)
        assert last_err is not None
        raise last_err
