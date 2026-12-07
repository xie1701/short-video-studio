# AGENTS.md

- **解释器**：始终用 `"$HOME/.short-video-studio/venv/bin/python"`。
- **唯一真值**：阶段契约见 `short-video-studio/scripts/pipeline_contracts.py`；改片路由见 `short-video-studio/scripts/edit_intent_router.py`；风格参数见 `short-video-studio/assets/style_spectrum/*.json`。
- **开发判断**：坚持 KISS 并复用 `common.py`；面向用户交付物必须用中文大白话，严禁泄漏术语、字段名或本机路径；禁止删改/跳过既有测试断言。
- **验证**：提交前运行 `dev_tools/repo_lint.py` 与 `unittest discover -s tests`；仅本地提交，勿 `git push`。
