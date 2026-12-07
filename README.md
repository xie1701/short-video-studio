# shortVideo-CCstudio

本地化短视频自动化制作工具链：整合语音/画面事件识别、节拍选镜（EDL）、动态字幕与花字包装、达芬奇 LUT 调色、FFmpeg 成片渲染、多端工程导出与黑白盒自动体检。

## 安装与部署

```bash
python3 install_skill.py --check-only   # 仅检测本机环境与目标目录
python3 install_skill.py                # 部署 short-video-studio
./install.sh                            # macOS / Linux 一键安装（Windows 用 install.ps1）
```

## 核心运行入口

统一使用工具链专属虚拟环境解释器：

```bash
"$HOME/.short-video-studio/venv/bin/python" short-video-studio/scripts/run_pipeline.py --help
```

- 阶段 JSON 契约真值：`short-video-studio/scripts/pipeline_contracts.py`
- 改片意图最小重算路由：`short-video-studio/scripts/edit_intent_router.py`
- 风格与因果密度唯一真值：`short-video-studio/assets/style_spectrum/*.json`

## 质量校验与测试

```bash
"$HOME/.short-video-studio/venv/bin/python" dev_tools/repo_lint.py
"$HOME/.short-video-studio/venv/bin/python" dev_tools/audit_consistency.py
"$HOME/.short-video-studio/venv/bin/python" short-video-studio/scripts/pipeline_contracts.py --check-causality
"$HOME/.short-video-studio/venv/bin/python" -m unittest discover -s tests -v
```

## 开源许可

随仓资产、字体与第三方组件授权说明见 `short-video-studio/THIRD_PARTY_NOTICES.md` 与 `short-video-studio/LICENSES/`。
