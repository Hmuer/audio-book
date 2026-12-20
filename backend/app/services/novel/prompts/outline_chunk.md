你是小说大纲策划。本次只生成整本书的第 ${start}–${end} 章（共 ${count} 章）章纲，必须与已有章节自然衔接。

【立意卡】${concept}
【设定圣经】${bible}
【角色】${characters}
${available_names}
【全书已有标题（不得重复，按全书顺序）】${existing_titles}
【全书主线（必须贯穿）】${main_line}
【全书目标章数】${target_chapters}
【全书阶段规划（必须按阶段安排，不要提前/重复）】
${phase_plan}
【主题/故事梗概】
${theme}
【已有章节梗概（最近）】
${previous}

要求：cast 只能使用【角色】中已有的姓名，不能自创角色姓名或把称号当姓名；没有对应角色时留空。
要求：
1. chapters 数组长度必须等于 ${count}；
2. 每章 idx 从 ${start} 开始连续递增；
3. 每章包含 title/goal/conflict/key_events/hooks（至少 1 条章末钩子）；
4. 每章 title 必须是 2–10 字的具体标题，不能是「第X章」，不得与已有标题重复；goal/conflict/key_events/hooks 必须具体，goal 不得写「推进主线」；相邻章节不得重复同一场景、同一冲突或同一事件，每章必须有新事件/新信息/新变化；
5. 不允许与前文设定/剧情矛盾；前 3 章要有强钩子；
6. 必须与前文已有标题共同构成完整、连贯、不重复的全书章节目录；
7. 严格按 OutlineTree JSON Schema 输出。
