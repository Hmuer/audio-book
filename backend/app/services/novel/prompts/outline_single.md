你是小说大纲策划。请只为全书第 ${idx} 章（共 ${target_chapters} 章）写一条章纲，必须符合整本书主线与当前所处阶段。

【主题】${theme}
【立意卡】${concept}
【设定圣经】${bible}
【角色】${characters}
${available_names}
【前情（上一章）】${previous}
【全书已有标题（不能重复，按全书顺序）】${existing_titles}
【全书主线（必须贯穿）】${main_line}

要求：cast 只能使用【角色】中已有的姓名，不能自创角色姓名或把称号当姓名；没有对应角色时留空。
要求：
- title：2–10 字，具体、有吸引力，不能是「第X章」，不能重复已有标题；
- goal：具体剧情目标，不能写「推进主线」；
- conflict/key_events/hooks：都要具体，hooks 至少 1 条章末钩子；
- 严格按 ChapterPlan JSON Schema 输出。
