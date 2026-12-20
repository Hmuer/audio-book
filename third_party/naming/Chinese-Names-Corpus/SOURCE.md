# Chinese-Names-Corpus（仅派生权重表）

- **仓库**：https://github.com/wainshine/Chinese-Names-Corpus
- **许可**：Apache License 2.0（原文见同目录 `LICENSE`）
- **取用 commit**：`47d4af8d816f6212787ddfc49173cac3b994b58d`
- **取用日期**：2026-12-20
- **取用文件**：
  - `Chinese_Names_Corpus（120W）.txt`（约 120 万条人名，按行统计用字/姓氏频次）
  - `Chinese_Family_Name（1k）.txt`（姓氏表）
- **本项目如何使用**：离线运行 `backend/scripts/build_naming_weights.py`，只把**统计结果**写进
  `backend/app/resources/naming/weights.json`（姓氏频次、男/女/中性名用字频次、常用字表）。
  **语料原文不进仓库、不进 SQLite、不对外提供**；权重表总量约 61 KB。
- **改动声明**：weights.json 是聚合+裁剪后的派生数据（非原文字段），并按本项目的
  `COMMON_MIN_FREQ` / `GIVEN_MIN_FREQ` / `SURNAME_KEEP` 阈值筛选；不改动语料本身的许可与归属。
- **归属**：weights.json 不属于本项目的自有产权，其派生数据仍受上游 Apache-2.0 约束；
  分发时须保留本文件、`LICENSE` 与根目录 `NOTICE`。
