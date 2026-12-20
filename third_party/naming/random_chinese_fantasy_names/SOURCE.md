# random_chinese_fantasy_names（仅作词根种子）

- **仓库**：https://github.com/hythl0day/random_chinese_fantasy_names
- **许可**：MIT License，`Copyright (c) 2021 Hetu (河图)`（原文见同目录 `LICENSE`；
  上游仓库里的 `LICENSE` 是符号链接，这里存的是链接目标的原文）
- **取用 commit**：`be593f939f58053ece6817d87c135ce5e6429965`
- **取用日期**：2026-12-20
- **取用文件（只读词根，不搬代码）**：
  - `www/random_names/data/name/{male,female,middle,family}.json`（人名用字/姓氏）
  - `www/random_names/data/creature/{creature,prefix,strange}.json`（妖兽）
  - `www/random_names/data/material/{material,postfix}.json`（炼器/法宝材质）
  - `www/random_names/data/talisman/{talisman,postfix,material}.json`（法宝）
  - `www/random_names/data/dao/{dao,title_male,title_female}.json`（境界/称号）
  - `www/random_names/data/place/{place,location,continent,zone,prefix,postfix}.json`（地名）
  - `www/random_names/data/organization/{clan,nation}.json`（宗门/组织）
  - `www/random_names/data/skill/{skill,prefix,numfix}.json`（功法）
  - `www/random_names/data/book/{prefix,postfix,book}.json`（书名）
  - `www/random_names/data/shared/{common,strange,color,spirit}.json`（通用修饰词）
- **本项目如何使用**：把这些词根**转成统一 JSON 词库**（`backend/app/resources/naming/*.json`，
  字段 `{"t": 词, "w": 权重, "tags": [...]}`），并做人工增补、改写标签体系（气质/年代）；
  未拷贝上游代码（`src/index.js`、`commonjs/index.js` 一行未用），只借"取字位 + 组合模板"的抽象思路。
- **改动声明**：词库条目经过清洗（去重、去脏词、补标签、按本项目模板重排），属于衍生数据；
  分发时保留本文件与 `LICENSE`，并在根目录 `NOTICE` 中列出。
