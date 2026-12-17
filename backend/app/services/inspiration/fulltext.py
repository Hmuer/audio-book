"""W292：候选正文抓取（仅供判定使用，绝不入库/落盘/进日志）。

设计约束（来自产品口径）：

- 只抓「标题相似度 ≥0.5」或「排名前 2」的候选，正文约 2000 字，用于给判定提供
  可引用的证据；抓不到就退回 ≤300 字摘要，判定记录里用 `fulltext`/`snippet` 标明。
- **串行 + 每次间隔 ≥1.5s**：不做并发，不对同一站连打；单次超时 10s。
- 遵守 robots：`Disallow` 命中的路径直接放弃（`robots_disallow`）。
- 反爬（403/429/验证码/JS 墙）**立即放弃该候选**（`fetch_blocked`），重试次数为 0。
- 正文只以字符串返回给判定器，本模块不写文件、不写 DB、不 logger 输出正文。
"""
from __future__ import annotations

import asyncio
import html as _html
import re
import time
from dataclasses import dataclass
from urllib import robotparser
from urllib.parse import urlsplit

import httpx

from .collect import _safe_get

#: 普通浏览器 UA（抓正文用；robots 按该 UA 与 `*` 规则判定）
FULLTEXT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
#: 正文截断长度（判定只用 2000 字左右，避免 prompt 与 token 失控）
FULLTEXT_CHARS = 2000
#: 串行抓取的最小间隔（秒）：一个候选发一次请求，不做并发
FULLTEXT_MIN_INTERVAL = 1.5
FULLTEXT_TIMEOUT_SECONDS = 10.0
#: 抽完正文少于这个字数视为「没抓到可用正文」（JS 墙/空壳页），退回摘要
FULLTEXT_MIN_TEXT = 300

#: 反爬/风控页的典型标记：命中即放弃，不重试
ANTI_BOT_MARKERS = (
    "百度安全验证", "安全验证", "请稍后重试", "访问过于频繁", "访问频次异常",
    "开启JavaScript", "请开启JavaScript", "验证码", "人机验证",
    "Just a moment", "cf-chl", "Attention Required", "Cloudflare",
    "403 Forbidden", "Access Denied", "Too Many Requests",
)

_SCRIPT_STYLE_RE = re.compile(
    r"<(script|style|noscript|svg|template)\b[^>]*>.*?</\1>", re.S | re.I
)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_BLOCK_TAG_RE = re.compile(
    r"</?(?:p|div|br|li|h[1-6]|section|article|tr|td|pre|blockquote)\b[^>]*>", re.I
)
_TAG_RE = re.compile(r"<[^>]+>", re.S)
_CJK_RE = re.compile(r"[\u3400-\u9fff]")
_PUNCT_RE = re.compile(r"[，。！？；：“”‘’…、]")
_WS_BLANK_RE = re.compile(r"[ \t\r\f\v]+")
_WS_LINE_RE = re.compile(r"\n{3,}")
#: 明显的页面框架文本（导航/面包屑/关闭提示），抽正文时剔掉
_FRAME_LINES = (
    "登录", "注册", "下载APP", "扫码", "客户端", "返回首页", "首页", "目录",
    "加入书架", "投推荐票", "上一章", "下一章", "章节列表", "展开", "收起",
    "Copyright", "版权所有", "版权所有©", "ICP备", "举报", "广告",
)


@dataclass(slots=True)
class FetchOutcome:
    """一次正文抓取的结果；`text` 为空即视为没抓到（判定退回摘要）。"""

    url: str
    text: str = ""
    reason: str = "ok"          # ok / robots_disallow / fetch_blocked / too_short / error
    status: int = 0
    bytes_in: int = 0

    @property
    def ok(self) -> bool:
        return bool(self.text)


def html_to_text(raw: str) -> str:
    """HTML → 纯文本（去脚本/样式/注释/标签，压空白，剔页面框架行）。"""
    if not raw:
        return ""
    text = _SCRIPT_STYLE_RE.sub("\n", raw)
    text = _COMMENT_RE.sub("\n", text)
    text = _BLOCK_TAG_RE.sub("\n", text)
    text = _TAG_RE.sub(" ", text)
    text = _html.unescape(text)
    text = _WS_BLANK_RE.sub(" ", text)
    lines = [ln.strip() for ln in text.split("\n")]
    out: list[str] = []
    for ln in lines:
        if not ln:
            continue
        # 页面框架/JS 残渣：短导航行、带属性的代码片段、模板变量
        if len(ln) < 12 and any(ln.startswith(m) or ln == m for m in _FRAME_LINES):
            continue
        if 'class="' in ln or "x-text" in ln or ln.startswith(("var ", "function ")):
            continue
        out.append(ln)
    body = "\n".join(out)
    return _WS_LINE_RE.sub("\n\n", body).strip()


def content_lines(text: str) -> str:
    """从抽出的全文里挑「像正文」的行：CJK ≥8 且有标点，或本身够长。

    抓来的页面一半是导航/面包屑/章节列表；不过滤会把 prompt 预算烧在框架文字上，
    判定也没有可引用的剧情句。过滤后太短就退回未过滤全文（宁可吵也不要空）。
    """
    kept: list[str] = []
    for ln in (text or "").split("\n"):
        line = ln.strip()
        if not line:
            continue
        if len(_CJK_RE.findall(line)) >= 8 and (
            _PUNCT_RE.search(line) or len(line) >= 25
        ):
            kept.append(line)
    filtered = _WS_LINE_RE.sub("\n\n", "\n".join(kept)).strip()
    return filtered if len(filtered) >= FULLTEXT_MIN_TEXT else (text or "")


def _cache_key(url: str) -> str:
    parts = urlsplit(url or "")
    host = (parts.hostname or "").lower()
    return f"{parts.scheme}://{host}" if host else ""


_ROBOTS_CACHE: dict[str, robotparser.RobotFileParser | None] = {}
_ROBOTS_LOCK = asyncio.Lock()
#: 全局串行节流（同一进程内所有正文抓取共享）
_FETCH_LOCK = asyncio.Lock()
_LAST_FETCH_AT = 0.0


async def _robots_for(client: httpx.AsyncClient, url: str) -> robotparser.RobotFileParser | None:
    """取目标站 robots（按 scheme://host 缓存）；取不到就当「无 robots」（放行）。"""
    base = _cache_key(url)
    if not base:
        return None
    if base in _ROBOTS_CACHE:
        return _ROBOTS_CACHE[base]
    async with _ROBOTS_LOCK:
        if base in _ROBOTS_CACHE:
            return _ROBOTS_CACHE[base]
        parser: robotparser.RobotFileParser | None = None
        try:
            resp = await _safe_get(
                client, f"{base}/robots.txt",
                headers={"User-Agent": FULLTEXT_UA}, timeout=5.0,
            )
            if resp.status_code == 200:
                parser = robotparser.RobotFileParser()
                parser.parse(resp.text.splitlines())
            elif resp.status_code == 404:
                parser = None
        except Exception:  # noqa: BLE001 - 取不到 robots 不阻塞抓取
            parser = None
        _ROBOTS_CACHE[base] = parser
        return parser


def _robots_allowed(parser: robotparser.RobotFileParser | None, url: str) -> bool:
    if parser is None:
        return True
    try:
        return parser.can_fetch(FULLTEXT_UA, url)
    except Exception:  # noqa: BLE001
        return True


async def _throttle(min_interval: float) -> None:
    """全局串行：两次抓取之间至少间隔 `min_interval` 秒。"""
    global _LAST_FETCH_AT
    async with _FETCH_LOCK:
        now = time.monotonic()
        wait = min_interval - (now - _LAST_FETCH_AT)
        if wait > 0:
            await asyncio.sleep(wait)
        _LAST_FETCH_AT = time.monotonic()


async def fetch_candidate_text(
    url: str, *, client: httpx.AsyncClient,
    chars: int = FULLTEXT_CHARS,
    min_interval: float = FULLTEXT_MIN_INTERVAL,
    timeout: float = FULLTEXT_TIMEOUT_SECONDS,
) -> FetchOutcome:
    """抓一个候选的正文；**最多一次请求**，失败即放弃（不重试多轮）。"""
    if not url or not _cache_key(url):
        return FetchOutcome(url=url, reason="error")
    parser = await _robots_for(client, url)
    if not _robots_allowed(parser, url):
        return FetchOutcome(url=url, reason="robots_disallow")
    await _throttle(min_interval)
    try:
        resp = await _safe_get(
            client, url, headers={"User-Agent": FULLTEXT_UA}, timeout=timeout,
        )
    except Exception:  # noqa: BLE001 - 超时/连接失败都算没抓到
        return FetchOutcome(url=url, reason="error")
    status = resp.status_code
    if status in (401, 403, 429, 451, 503):
        return FetchOutcome(url=url, reason="fetch_blocked", status=status)
    if status >= 400:
        return FetchOutcome(url=url, reason="error", status=status)
    ctype = str(resp.headers.get("content-type", "")).lower()
    if ctype and "html" not in ctype and "text" not in ctype and "json" not in ctype:
        return FetchOutcome(url=url, reason="error", status=status)
    raw = resp.text or ""
    if any(mark in raw for mark in ANTI_BOT_MARKERS):
        return FetchOutcome(url=url, reason="fetch_blocked", status=status,
                            bytes_in=len(raw))
    text = content_lines(html_to_text(raw))
    if len(text) < FULLTEXT_MIN_TEXT:
        return FetchOutcome(url=url, reason="too_short", status=status,
                            bytes_in=len(raw))
    return FetchOutcome(url=url, text=text[:chars], reason="ok",
                        status=status, bytes_in=len(raw))
