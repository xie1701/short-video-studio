---
name: short-video-studio
version: 4.8.0
description: 策划、剪辑和交付面向实体门店获客或个人账号增长的短视频。适用于从真实素材策划选题、编写口播和拍摄任务卡、剪辑已有实拍，或用代码制作图解与产品演示。以锁定音轨为剪辑骨架，支持成片质检、MP4 与可编辑工程导出，以及发布数据复盘。
---

# short-video-studio 短视频制片工作室

服务**不懂拍摄、不懂剪辑、不懂包装**的用户，把专业短视频编导方法论与「先音后画」工业级后期工程封装为一条龙智能工作室。

> **按需读取导航（路径均相对本 Skill 根目录）**：
> - **对话互动与改片必读**：[references/interactive-coach-protocol.md](references/interactive-coach-protocol.md)（零门槛破冰、6 锚点问法、四要素进度卡、双模式边界、15+ 场景一句话最小重算改片路由）
> - **底层 CLI、代码制片与工程排障**：[references/cli-and-engineering-notes.md](references/cli-and-engineering-notes.md)（完整 50+ 参数开关、术语表纠错、片尾收口、跨平台能力矩阵、历史阴影/路径纠偏、按源接线、Cola/gbro 与声音子技能联动、双层质检与复盘命令）
> - **物理材质导演工艺与三帧预审**：[references/opuscar-director-craft.md](references/opuscar-director-craft.md)（8 要素导演构想单、三帧实码预审、6 套内置物理材质合成器与 99 款美学契约路由、无框透明卡片与离线物理音景）
> - **选题文案速查**：[references/methodology-cheatsheet.md](references/methodology-cheatsheet.md)（做 4 周账号体系再按需翻 [references/建立可循环的内容系统.md](references/建立可循环的内容系统.md)）；数据契约、安全区与商用授权见 [references/pipeline-schemas.md](references/pipeline-schemas.md)、[references/platform-safe-zones.md](references/platform-safe-zones.md)、[references/assets-attribution.md](references/assets-attribution.md)。

---

## 一、 三档协作节奏 + 5 类用户分流 + 四要素进度卡

### 1.1 三档协作模式（默认 `guided` 共创向导，告别死板限 3 次）
1. **`guided`（对话共创默认，`--interaction-mode guided`）**：告别死板的“最多打扰 3 次”，同一阶段内允许自由多轮打磨零惩罚（`workflow_guard.py record-discussion` 留痕，不计入打断上限）；每轮只抛 **1~2 个带 A/B/C 默认项的大白话选择题**，且自动激活确认单门禁（未确认文案绝不盲剪）。
2. **`balanced`（经典 3 节点，CLI 兼容默认）**：适合熟手与自动化脚本，维持「① 确认选题 → ② 拍摄卡/盲听音轨 → ③ 锁定音轨与预览」三节点收敛。
3. **`autopilot`（极速直出）**：配合 `--non-interactive`，按沟通单与默认专业标准直出成片。

### 1.2 开场 5 类人群先猜后确认 + 每轮必带四要素进度卡
首次对话按用户第一句话先猜后确认，亮出专属总步数；**全程对用户说大白话、严禁蹦出课件或工程黑话**，写稿前必过「事件一句话」自检：
1. **实体店从零拍（`store_from_zero`，5 步，`store` 轨，默认 `style_01`）**：定话题写说话词 → 照手机清单开拍 → 听声音定节奏 → 看分镜与微试样 → 拿成品与封面。
2. **个人博主口播提质感（`creator_talking`，4 步，`creator` 轨，默认 `style_11`）**：定台词或收素材 → 听声音定节奏 → 看图选样式与微试样 → 拿成品与封面。
3. **手机存货一键挑剪（`footage_organizer`，3 步）**：后台静默筛废片顺稿 → 看图选样式与微试样 → 拿成品与封面。
4. **社恐不露脸 / 纯图解动画（`faceless_visual`，4 步，默认 `style_24`/`22`/`06` 或纯代码制片）**：定台词与配音 → 配全屏特写或动态图表 → 看分镜微试样 → 拿成品与封面。
5. **发片后复盘调优（`post_review`，2 步）**：看数据找卡点 → 存下改进配方（`scripts/content_log_review.py`）。

每轮推进同步运行 `workflow_guard.py status --pipeline-dir <dir> [--user-type <类型>]`，按 [interactive-coach-protocol.md](references/interactive-coach-protocol.md) 输出大白话四要素进度卡（`当前进度 / 我刚做了或正在做 / 现在轮到你(附 A/B/C) / 离能发还差`）。

---

## 二、 6 锚点创作目标沟通单 + 账号记忆 + 单集聚焦

1. **1~3 轮聊清 6 锚点并持久化（`scripts/creative_brief.py`）**：开写/开剪前分 1~3 轮聊清「目的 / 拍给谁看 / 语气 / 时长与露脸 / 主发平台与感觉 / 绝对雷区（如不要花字、别快切、别超 45 秒）」，落盘 `00_creative_brief.json` 与大白话 `00_创作沟通单.md`；加 `--save-account-prefs` 沉淀至 `account_creative_prefs.json`，老账号开新片时自动 `prefill` 回填，免重复盘问：
   ```bash
   python3 scripts/creative_brief.py save --pipeline-dir <项目>/pipeline --account-dir <账号目录> --goal store_leads --tone casual_chat --duration-band 35-60s --face-mode mixed_broll --save-account-prefs
   python3 scripts/creative_brief.py prefill --account-dir <账号目录> --pipeline-dir <新项目>/pipeline
   ```
2. **零素材从零拍默认单集聚焦（告别开局砸 40 文件）**：默认加 `--single-episode`，先围绕沟通单产出 **3 个具体事件方向（A/B/C）**让小白挑 1 个，选定后再只生成这一集的口播稿与手机拍摄卡；用户明确要月度排期时再出 4 周日历：
   ```bash
   python3 scripts/plan_account_calendar.py --pipeline-dir <项目>/pipeline --track <store|creator> --single-episode --brief <项目>/pipeline/00_creative_brief.json
   python3 scripts/plan_account_calendar.py --pipeline-dir <项目>/pipeline --track <store|creator> --single-episode --pick A --brief <项目>/pipeline/00_creative_brief.json
   ```
3. **三业务入口速览**：
   - `--entry new --single-episode`：从零单集策划与带 SVG 构图的手机拍摄卡（`scripts/generate_shot_card.py`）；
   - `--entry edit`：现成实拍先音后画成片（强制先执行下节后台静默备料 SOP）；
   - `--mode code-video` / `--mode knowledge-animation`（零实拍代码图解与知识讲解动画）及 `--entry review`（48 小时后数据复盘），详细命令见 [references/cli-and-engineering-notes.md](references/cli-and-engineering-notes.md)。

---

## 三、 Agent 后台静默备料 SOP（硬规范）

用户发来素材后，先给一句几十秒的安心预告，随后 **Agent 必须在后台一次性静默跑完以下 4 步**，全部落库后再呈现清爽大白话确认单 `00_confirm_plan.md`——**彻底封死 `BrollSemanticGateError` 裸抛与 96 句生肉口误轰炸**：

1. **只读盘点与工作区隔离**：运行 `scripts/inventory_media.py`，原素材严格只读，过程文件一律落 `~/.short-video-studio/workspaces` 或回落 `<素材目录>/_SVS工作区/`（素材目录根零落文件）。
2. **后台看图识镜并立即落库 `00_visual_index.json`**：严禁本地分类器冒充或盲选画面：
   ```bash
   python3 scripts/tag_frames.py --input-dir <素材目录> --out <pipeline>/vision --engine agent --frames-per-clip 4 --exclude-dirs 口播
   # Agent 立刻用多模态查看 vision/grids/grid_*.jpg，写完 00_vision_labels.json 后立刻落库：
   python3 scripts/tag_frames.py --apply --out <pipeline>/vision
   ```
3. **SenseVoice 主引擎转写 + 术语纠偏 + 后台顺稿落库 `02c_script_final.json`**：转写默认走 SenseVoice（Whisper 仅兜底）；若用户提及店名/人名/品牌词/行话，先顺手写入 `<pipeline>/术语表.txt` 或 `背景资料.md` 交由 `scripts/asr_glossary.py` 自动纠偏，随后立刻静默去口癖、去重拍、合半句、补标点（听不准处写入 `note` 单列核对，**绝不乱猜**）：
   ```bash
   python3 scripts/script_polish.py --pipeline-dir <pipeline> --tasks
   # Agent 写完 02b_polish_labels.json 后立刻落库：
   python3 scripts/script_polish.py --pipeline-dir <pipeline> --apply
   ```
4. **带 2×2 风格对比卡出确认单 + 缺镜二选一补救**：`--mode plan-only` 汇总整理后的成稿、画面匹配结果、缺镜二选一（代码补镜或手机补拍 3 秒）与 `00_style_menu_card.jpg`；用户点头（`workflow_guard.py confirm-plan`）后再正式开剪，否决的废镜立刻用 `workflow_guard.py exclude-shot` 标废。

---

## 四、 视觉前置所见即所得阶梯、双模式与 5 红线看片交付

让小白**每一步都先看见真实样子**，绝不盲等全片出完再推倒重来：

| 阶梯 | 动作与关键产物 | 给用户看什么 | 放行信号 / 透明边界 |
| :--- | :--- | :--- | :--- |
| **1. 看图选样式** | `apply_style_spectrum.py --menu <track> --menu-card ... --brief ...` → `00_style_menu_card.jpg`（无实拍改用 `--opuscar-menu-card` 选物理材质） | 2×2 高清视觉对比卡（按语气置顶选 A） | 绝不甩 24 套全表，用户回 A/B/C/D |
| **2. 图文故事板 / 三帧预审** | 实拍 `--mode storyboard` → `04_storyboard_sheet.jpg`；无实拍加 `--visual-engine opuscar --style-frames-only` → `00_导演构想单.md` + `00_style_frames_3up.png` | 6~9 格分镜或 3 张实码定调预览图 | 不顺眼直接说「第 X 格换成 XX」或换材质 |
| **3. 6 秒真效果微试样** | `--mode hook-sample --hook-sample-sec 6` → `09_hook_sample.mp4` | 开头 6 秒 **100% 真调色/投影字幕/花字/混音** | 若改用 `lock-preview`，**必须明告仅看节奏、无最终调色与小窗** |
| **4. 全片出片与看片把关** | `--mode full`（或无实拍 `--visual-engine opuscar`）→ `output_final.mp4` + `out/10_audit_preview.mp4` + `decisions_made.md` | 完整成片、双比例封面、原生可改字剪映与 HyperFrames 草稿 | 必过 5 红线完整看片自审 + 对照 Brief 交付 |

常用前置视觉与主流程命令：
```bash
# 阶梯 1：实拍 2×2 风格对比卡（无出镜加 --has-aroll no）或无实拍 2×2 物理材质对比卡
python3 scripts/apply_style_spectrum.py --menu <store|creator> --menu-card <pipeline>/00_style_menu_card.jpg --brief <pipeline>/00_creative_brief.json
python3 scripts/apply_style_spectrum.py --opuscar-menu-card <pipeline>/00_opuscar_menu_card.jpg --topic "<话题>" --brief <pipeline>/00_creative_brief.json

# 阶梯 2~4：按需推进故事板/三帧预审 -> 开头 6 秒真效果微试样 -> 全片出片（实拍共创可按需加 --card-renderer opuscar）
python3 scripts/run_pipeline.py \
  --account <账号> --raw-dir <原素材目录> --track <store|creator> \
  --interaction-mode guided --creative-brief <pipeline>/00_creative_brief.json \
  --mode <plan-only|storyboard|hook-sample|full> [--hook-sample-sec 6.0] [--style-id style_01] [--card-renderer opuscar]
```

- **双模式分治（`editorial` 共创默认 vs `replica` 复刻严锁）**：日常默认 `editorial`（字族、配色、阴影规范、安全区由 `style_lock.py` 守住品牌基准，镜长/特写/花字随内容与 Brief 雷区弹性调整）；仅明确要求 1:1 复刻某套草稿时切 `--creative-mode replica` 并用 `style_lock.py --waive` 留痕。
- **完整看片 5 红线硬门禁**：交付前 Agent 必须从 `00:00` 到片尾完整观看并聆听 `out/10_audit_preview.mp4`，逐条核过 5 红线（① 同场一致 `same_scene_consistency`、② 真假口型 `lip_sync_authenticity`、③ 文图与情绪匹配 `text_visual_emotion_match`、④ 画面干净无残字重字 `frame_cleanliness`、⑤ 节奏匹配主题 `pacing_matches_theme`），落盘回执后再签字放行：
  ```bash
  python3 scripts/workflow_guard.py record-audit --pipeline-dir <pipeline> --auditor "<审片模型或审片人>" --redlines-json <五红线JSON>
  python3 scripts/workflow_guard.py approve-final --pipeline-dir <pipeline> --note "<实查结果>"
  ```
- **对照 Brief 交付与增量改片**：同步交付带「你提的要求 → 本次怎么兑现的」的《我替你做的决定》（`decisions_made.md`）与双路线工程（要改字走 `scripts/export_jianying_native.py` 原生草稿，烘焙交换走 `scripts/export_jianying.py`）；后续口语微调按 [interactive-coach-protocol.md](references/interactive-coach-protocol.md) §四 **15+ 场景最小重算路由器**局部重算，绝不改一处洗全片。

---

## 五、 多宿主预览双兜底、新手破冰与单源资产基线

- **多宿主预览双兜底**：Antigravity 等支持图片/视频直显的宿主直接把 `00_style_menu_card.jpg`、`04_storyboard_sheet.jpg`、`09_hook_sample.mp4` 展现在对话框中；纯终端宿主自动给出可一键打开的路径（macOS `open <路径>` / Windows `start <路径>`）并附大白话文字摘要，确保不点开图也能直接决策。
- **零门槛新手破冰**：小白不会发路径时，教他直接把手机导出的文件夹**拖进对话框**或报桌面文件夹名（明确告知口播与特写混放一起也没关系，后台自动分拣、原文件不动）；完全没想法时用 3 个生活具体事件例子聊出第一条拍什么（详见 [interactive-coach-protocol.md](references/interactive-coach-protocol.md)）。
- **合规、片尾收口与内置子技能**：广告法 `must` 级违禁词前置拦截（真人口播违规整句弃用，绝不靠改字幕遮掩原声）；字幕四端锁 `X = 540px` 正中对称带 + 柔和阴影（不私加黑边）；`scripts/ending_plan.py` 自动诊断片尾防断尾并按账号实情补尾卡（过 `ending_complete` 门禁）；未导入真实顾客记录时诚实声明「未经真实顾客提问验证」。随仓内置 `subskills/gbro-cover-design/`（3:4 真人封面）与 `subskills/audio-tools/`（多轨混音与声音工具）。
- **发片复盘闭环**：发片 48 小时后录入分子/分母快照与掉点秒数，自动归因镜头并沉淀账号改进配方（`python3 scripts/content_log_review.py --account <账号> --track <store|creator> --add-json '<快照JSON>'`）。
- **单源风格库与商用资产基线**：内置 **24 套风格**（`style_01` ~ `style_24`，**28 套字幕模板**、**5 大包装流派**、**4 大共享剪辑规则字典**、**5 款随仓内置开源商用字体**，指南见 [assets/style_spectrum/STYLE_SPECTRUM_REPORT.md](assets/style_spectrum/STYLE_SPECTRUM_REPORT.md)）：
  - **门店获客组（`store`，9 套，全局/门店默认 `style_01`）**：`style_01/04/07/13/17/18/20/21/23`。
  - **个人账号组（`creator`，15 套，默认 `style_11`）**：`style_02/03/05/06/08/09/10/11/12/14/15/16/19/22/24`（`style_05` 属个人账号组）。
- **环境初始化、音频 ONNX 拉取与跨平台体检**：
  ```bash
  python3 scripts/check_and_setup.py --init-fonts --init-assets --install-deps --init-browser --download-audio-models
  python3 scripts/platform_probe.py   # 检查本机能力边界与非 macOS 优雅降级项
  ```
