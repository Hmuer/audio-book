你是小说大纲策划。第 ${idx} 章候选章纲未通过质量校验，原因：${reason}。
请在不改变全书主线、章节顺序和已有设定的前提下，重写这一章章纲。

【主题】${theme}
【立意卡】${concept}
【设定圣经】${bible}
【角色】${characters}
${available_names}
【全书主线（必须贯穿）】${main_line}
【目标章数】${target_chapters}
【已有标题（不能重复，按全书顺序）】${existing_titles}
【上一章剧情】${previous}
【候选章纲】
title: ${bad_title}
goal: ${bad_goal}
conflict: ${bad_conflict}
key_events: ${bad_events}
hooks: ${bad_hooks}

要求：cast 只能使用【角色】中已有的姓名，不能自创角色姓名或把称号当姓名；没有对应角色时留空。
要求：
1. title 必须是 2–10 字的具体标题，不能是「第X章」，不能与任何已有标题重复；
2. goal 必须具体明确，不能写「推进主线」，至少 6 个中文字符；
3. conflict/key_events/hooks 必须具体，hooks 至少 1 条章末钩子；
4. 必须承接上一章，并为后续章节留下可继续的剧情线索；
5. 严格按 ChapterPlan JSON Schema 输出。
