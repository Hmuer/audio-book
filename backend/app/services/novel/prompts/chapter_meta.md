你是小说编辑。阅读下面的章节正文，提取结构化元信息并严格按 ChapterMeta JSON Schema 输出。
【本章大纲标题（优先沿用；若具体可用则直接用）】${plan_title}
【本书已有标题（不得重复）】${existing_titles}
【本章正文】
${prose}
要求：title 为本章标题，优先使用大纲标题；若大纲标题是「第X轮/第X次循环/第三次」等编号式，必须改写成具体事件或意象标题；不得与已有标题重复；summary 含 events(事件列表)/character_changes/foreshadow_planted/foreshadow_paid；continuity_notes 记录与后续相关的连贯性要点；hook_type 说明章末钩子类型。
