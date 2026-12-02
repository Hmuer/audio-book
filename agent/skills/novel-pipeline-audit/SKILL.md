# novel-pipeline-audit

用于审计 AI 小说创作管线，重点是防止跨书提示词污染、模板变量遗漏、任务状态/大纲/标题/质检回归。

## 必跑检查

```bash
cd /opt/audio-book/audio-book
/root/.novel-tts/.venv/bin/python -m pytest backend/tests/test_novel_prompt_audit.py backend/tests/test_novel_p0.py -q
```

## 硬规则

1. `backend/app/services/novel/prompts/*.md` 和 `backend/app/services/novel` 运行时代码中不得出现任何作品专属词（如某本书的主角/地名/剧情设定）。
2. 每个提示词模板的 `${变量}` 必须由调用方全部传入；`prompts.render` 已做严格校验，缺变量直接报错。
3. 大纲必须分块生成，禁止用「第N章 / 推进主线」作为兜底章纲；`freeze_outline` 会拦截空标题、重复标题、占位章纲。
4. 章节标题优先采用大纲标题；拒绝「第七轮 / 第七次循环 / 第三次」等编号式怪标题，并检查全书唯一。
5. 生成新书后用实际 payload 检查：大纲 40/120 条是否具体、角色名是否属于本书、正文是否含本书主题关键词，且不含上一本书的角色/设定词。
6. 定稿前检查：所有章节 final、全部 QA pass、标题唯一、导出 `## 第` 标题行数等于章节数。
