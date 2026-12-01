"""小说导出（P0：md / txt；epub/docx 留待 P1，新写而非复用旧项目）。"""
from __future__ import annotations

import re


def chapter_heading(idx: int, title: str) -> str:
    title = (title or "").strip()
    # 保证「第N章 标题」独立一行，匹配现有 CHAPTER_SPLIT_PATTERNS
    if not title:
        return f"第{idx}章"
    if re.match(r"^第[0-9零〇一二三四五六七八九十百千两]+[章回节]", title):
        return title
    return f"第{idx}章 {title}"


def assemble_markdown(title: str, chapters: list[tuple[int, str, str]], metadata: dict | None = None) -> str:
    meta = metadata or {}
    lines: list[str] = [f"# {title or '未命名'}", ""]
    if meta.get("description"):
        lines += ["## 简介", "", str(meta["description"]), ""]
    if meta.get("selling_points"):
        lines += ["## 卖点", "", str(meta["selling_points"]), ""]
    for idx, ch_title, content in sorted(chapters, key=lambda x: x[0]):
        lines.append(f"## {chapter_heading(idx, ch_title)}")
        lines.append("")
        lines.append((content or "").strip())
        lines.append("")
    return "\n".join(lines)


def assemble_txt(title: str, chapters: list[tuple[int, str, str]], metadata: dict | None = None) -> str:
    meta = metadata or {}
    lines: list[str] = [f"{title or '未命名'}", "=" * 40, ""]
    if meta.get("description"):
        lines += ["【简介】", str(meta["description"]), ""]
    for idx, ch_title, content in sorted(chapters, key=lambda x: x[0]):
        lines.append(chapter_heading(idx, ch_title))
        lines.append("")
        lines.append((content or "").strip())
        lines.append("")
    return "\n".join(lines)


def export_bytes(title: str, chapters: list[tuple[int, str, str]], fmt: str,
                 metadata: dict | None = None) -> tuple[bytes, str, str]:
    """返回 (bytes, filename, media_type)。"""
    fmt = (fmt or "txt").lower()
    safe_title = re.sub(r"[\\/:*?\"<>|]", "_", title or "novel")
    if fmt == "md":
        text = assemble_markdown(title, chapters, metadata)
        return text.encode("utf-8"), f"{safe_title}.md", "text/markdown; charset=utf-8"
    if fmt == "txt":
        text = assemble_txt(title, chapters, metadata)
        return text.encode("utf-8"), f"{safe_title}.txt", "text/plain; charset=utf-8"
    raise ValueError(f"暂不支持的导出格式: {fmt}（P0 仅 md/txt）")
