"""小说导出：md / txt / epub / docx（P1）。含 AI 生成显式标识。

- 章节标题统一为「第N章 标题」独立行（匹配现有 CHAPTER_SPLIT_PATTERNS）。
- epub 用 ebooklib（已在依赖中）；docx 用 python-docx（可选依赖，缺失则报错）。
- 导出内容内嵌显式 AI 标识，满足《AI 生成合成内容标识办法》显式标识要求。
"""
from __future__ import annotations

import html
import re
import uuid

AI_LABEL = "本作品由 AI 辅助生成，发布/传播请遵守平台关于 AI 生成内容标识的相关规定。"

_CHAPTER_PREFIX_RE = re.compile(r"^\s*#{0,3}\s*第[0-9零〇一二三四五六七八九十百千两]+章[\s:：、，,.-]*")
_END_MARKERS = ("（本章完）", "(本章完)", "—本章完—", "-本章完-", "【本章完】")


def clean_title(title: str) -> str:
    """去掉标题里自带的“第X章”前缀，避免与导出章号重复/错号。"""
    raw = (title or "").replace("\u200b", "").replace("\u200c", "").replace("\u200d", "").replace("\ufeff", "")
    raw = re.sub(r"\s+", "", raw).strip()
    return _CHAPTER_PREFIX_RE.sub("", raw).strip()


def clean_body(content: str) -> str:
    """去掉正文开头的章节标题行与结尾的“本章完”标记，避免导出重复。"""
    lines = (content or "").replace("\r\n", "\n").split("\n")
    while lines:
        s = lines[0].strip()
        if not s:
            lines.pop(0); continue
        # 去掉正文开头任何 Markdown 标题行（含「第九天：最后采购」这类非标准章标题）
        if s.startswith("#") or _CHAPTER_PREFIX_RE.match(s):
            lines.pop(0); continue
        break
    text = "\n".join(lines).strip()
    for m in _END_MARKERS:
        if text.endswith(m):
            text = text[:-len(m)].rstrip()
            break
    return text


def chapter_heading(idx: int, title: str) -> str:
    clean = clean_title(title)
    return f"第{idx}章 {clean}".strip()


def _sorted(chapters):
    return sorted(chapters, key=lambda x: x[0])


def assemble_markdown(title: str, chapters, metadata: dict | None = None) -> str:
    meta = metadata or {}
    lines = [f"# {title or '未命名'}", "", f"> {AI_LABEL}", ""]
    if meta.get("description"):
        lines += ["## 简介", "", str(meta["description"]), ""]
    if meta.get("selling_points"):
        lines += ["## 卖点", "", str(meta["selling_points"]), ""]
    for idx, ch_title, content in _sorted(chapters):
        lines += [f"## {chapter_heading(idx, ch_title)}", "", clean_body(content), ""]
    return "\n".join(lines)


def assemble_txt(title: str, chapters, metadata: dict | None = None) -> str:
    meta = metadata or {}
    lines = [f"{title or '未命名'}", "=" * 40, f"【说明】{AI_LABEL}", ""]
    if meta.get("description"):
        lines += ["【简介】", str(meta["description"]), ""]
    for idx, ch_title, content in _sorted(chapters):
        lines += [chapter_heading(idx, ch_title), "", clean_body(content), ""]
    return "\n".join(lines)


def _assemble_epub(title: str, chapters, metadata: dict | None = None) -> bytes:
    from ebooklib import epub

    meta = metadata or {}
    book = epub.EpubBook()
    book.set_identifier("urn:uuid:" + str(uuid.uuid5(uuid.NAMESPACE_URL, "novel:" + (title or "untitled"))))
    book.set_title(title or "未命名")
    book.set_language("zh")
    desc = (meta.get("description") or "") + "\n" + AI_LABEL
    book.add_metadata("DC", "description", desc)

    spine = ["nav"]
    toc = []
    for idx, ch_title, content in _sorted(chapters):
        heading = chapter_heading(idx, ch_title)
        paras = "".join(
            f"<p>{html.escape(p)}</p>" for p in clean_body(content).split("\n") if p.strip()
        )
        item = epub.EpubHtml(title=heading, file_name=f"chap_{int(idx):04d}.xhtml", lang="zh")
        item.content = f"<h1>{html.escape(heading)}</h1>{paras}"
        book.add_item(item)
        spine.append(item)
        toc.append(item)
    book.toc = tuple(toc)
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = spine
    import io
    buf = io.BytesIO()
    epub.write_epub(buf, book)
    return buf.getvalue()


def _assemble_docx(title: str, chapters, metadata: dict | None = None) -> bytes:
    try:
        from docx import Document
        from docx.shared import Pt
    except Exception as e:  # noqa: BLE001
        raise ValueError("docx 导出需要安装 python-docx（pip install python-docx）") from e
    import io

    meta = metadata or {}
    doc = Document()
    doc.add_heading(title or "未命名", level=0)
    p = doc.add_paragraph(AI_LABEL)
    p.runs[0].italic = True
    if meta.get("description"):
        doc.add_heading("简介", level=1)
        doc.add_paragraph(str(meta["description"]))
    for idx, ch_title, content in _sorted(chapters):
        doc.add_heading(chapter_heading(idx, ch_title), level=1)
        for para in clean_body(content).split("\n"):
            if para.strip():
                doc.add_paragraph(para)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def export_bytes(title: str, chapters, fmt: str, metadata: dict | None = None) -> tuple[bytes, str, str]:
    fmt = (fmt or "txt").lower()
    safe = re.sub(r"[\\/:*?\"<>|]", "_", title or "novel")
    if fmt == "md":
        return assemble_markdown(title, chapters, metadata).encode("utf-8"), f"{safe}.md", "text/markdown; charset=utf-8"
    if fmt == "txt":
        return assemble_txt(title, chapters, metadata).encode("utf-8"), f"{safe}.txt", "text/plain; charset=utf-8"
    if fmt == "epub":
        return _assemble_epub(title, chapters, metadata), f"{safe}.epub", "application/epub+zip"
    if fmt == "docx":
        return (_assemble_docx(title, chapters, metadata), f"{safe}.docx",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    raise ValueError(f"不支持的导出格式: {fmt}（支持 md/txt/epub/docx）")
