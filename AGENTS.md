# Repository workflow

- When a change affects requirements, configuration, startup or deployment, architecture, directory structure, core processing, or user-facing features, update the relevant README sections in the same change. Keep commands and paths aligned with the code.
- After validating repository changes, commit and push them to `main`. Do not deploy or restart the service after pushing; the user manually runs `/opt/audio-book/reinstall.sh` when ready. Preserve runtime data under `$NOVEL_TTS_HOME`; do not replace the repository directory to deploy.
- 所有前端 UI/UX 改动必须先阅读并遵循 `docs/design-language.md`；新增页面/弹窗/列表/状态/文案沿用项目设计语言，不另起一套视觉风格。
