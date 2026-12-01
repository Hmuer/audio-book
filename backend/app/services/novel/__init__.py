"""AI 小说创作（novel）服务包。

P0 结构：
- schemas: 结构化输出 Pydantic 模型
- prompts: 提示词模板加载
- usage: LLM 用量/成本记账
- qa: 硬规则质检 + 质量评分
- memory: 记忆装配（P0 简化：最近 K 章摘要）
- orchestrator: 阶段编排（concept/bible/characters/outline/write/qa/finalize）
- exporter: md/txt 导出
- audiobook_bridge: 定稿 → Project → prepare → Build
"""
