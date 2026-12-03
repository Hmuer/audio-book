"""提示词加载与渲染。

约定（见 docs/ai-novel-creation/04）：
- 模板外置在 `prompts/{name}.md`，用 `${var}` 占位；
- 渲染时严格检查模板所需变量；缺失变量直接报错，避免静默把「${var}」送进模型。
- 模板必须存在；文件缺失直接报错，绝不回退到可能过期的内置文本（防止跨书设定污染）。
"""
from __future__ import annotations

from pathlib import Path
import re

_PROMPT_DIR = Path(__file__).parent / "prompts"
PROMPT_VERSION = "2026-12-03"




def render(name: str, **kwargs: object) -> str:
    """渲染模板：从 prompts/{name}.md 读取；缺文件/缺变量直接报错。"""
    text = None
    path = _PROMPT_DIR / f"{name}.md"
    try:
        if path.exists():
            text = path.read_text(encoding="utf-8")
    except Exception:
        text = None
    if text is None:
        raise FileNotFoundError(f"提示词模板缺失：{path}（不会回退到旧默认提示词）")
    required = set(re.findall(r"\$\{([A-Za-z0-9_]+)\}", text))
    missing = sorted(required - set(kwargs))
    if missing:
        raise ValueError(f"提示词模板「{name}」缺少变量：{', '.join(missing)}")
    for key, value in kwargs.items():
        text = text.replace("${" + key + "}", str(value))
    return text
