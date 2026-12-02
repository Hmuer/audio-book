你是小说大纲策划。本次只生成整本书的第 ${start}–${end} 章（共 ${count} 章）章纲，必须与已有章节自然衔接。

【立意卡】${concept}
【设定圣经】${bible}
【角色】${characters}
【全书已有标题（不得重复）】${existing_titles}
【全书目标章数】${target_chapters}
【已有章节梗概（最近）】
${previous}

要求：
1. chapters 数组长度必须等于 ${count}；
2. 每章 idx 从 ${start} 开始连续递增；
3. 每章包含 title/goal/conflict/key_events/hooks（至少 1 条章末钩子）；
4. 每章 title 必须是 2–10 字的具体标题，不能是「第X章」，不得与已有标题重复；goal/conflict/key_events/hooks 必须具体，goal 不得写「推进主线」；
5. 不允许与前文设定/剧情矛盾；前 3 章要有强钩子；
5. 严格按 OutlineTree JSON Schema 输出。
