# CLI 参数清单、工程架构契约与历史排障笔记

本文档承接 [../SKILL.md](../SKILL.md) 下沉的全部底层 CLI 开关、三入口专项命令、双模式工程细节、按源接线规范与历史实测排障记录，供 Agent 查表执行与开发者维护使用。

> **路径约定**：文中 `scripts/...`、`references/...`、`assets/...`、`subskills/...` 均相对于 `short-video-studio/` Skill 根目录。面向用户的对话话术、6 锚点沟通单问法与 15+ 场景一句话改片路由见 [interactive-coach-protocol.md](interactive-coach-protocol.md)。

---

## 一、 端到端主命令（`scripts/run_pipeline.py`）

一键跑通端到端流水线（全局/门店轨默认 `style_01`，个人博主轨默认 `style_11`，自动落盘 `out/` 并清理大体积临时文件）：

```bash
python3 scripts/run_pipeline.py \
  --account <账号> \
  --raw-dir <原素材目录> \
  --track <store|creator> \
  --entry <new|edit|review> \
  --mode <plan-only|storyboard|hook-sample|lock-preview|full|code-video|knowledge-animation|reedit-visuals|relock-voice|patch-lines|render-locked> \
  [--interaction-mode guided|balanced|autopilot] \
  [--creative-brief <项目目录>/pipeline/00_creative_brief.json] \
  [--hook-sample-sec 6.0] \
  [--single-episode] \
  [--creative-mode editorial|replica] \
  [--preset quick|editorial|replica] \
  [--sfx-mode editorial|legacy] \
  [--mix-profile auto|editorial|legacy] \
  [--style-id style_01] \
  [--pro-director] \
  [--director-plan <03b_director_plan.json>] \
  [--non-interactive] \
  [--require-plan-confirm] \
  [--keep-edl] \
  [--no-flower-text] \
  [--prefer-broll-only] \
  [--patch-json <patches.json>] \
  [--agent cola] \
  [--raw-intel <00_raw_intel.json>] \
  [--sources-json <sources.json>] \
  [--visual-index <00_visual_index.json>] \
  [--asr-engine auto|sensevoice|whisper] \
  [--no-vision-package] \
  [--no-polish] \
  [--licenses-json <licenses.json>] \
  [--dialect mandarin|cantonese|dialect] \
  [--store-anchor <门店名>] \
  [--multi-speaker] \
  [--hook-variants 2] \
  [--platform <平台名>] \
  [--visual-engine legacy|opuscar] \
  [--opuscar-style <slug>] \
  [--card-renderer legacy|opuscar] \
  [--style-frames-only] \
  [--exports auto|mp4|jianying|hyperframes|both]
```

### 三档协作模式与 CLI 兼容口径
- **`--interaction-mode guided`**（对话共创默认）：支持同阶段自由多轮打磨零惩罚（`workflow_guard.py record-discussion` 记账，不消耗打断预算）；未传 `--non-interactive` 时自动激活确认单门禁，避免未对齐文案直接全片渲染。
- **`--interaction-mode balanced`**（CLI 老默认，保障既有批跑与自动化脚本零回归）：经典 3 节点打断上限（① 选题脚本 → ② 拍摄卡/盲听音轨 → ③ 锁定音轨与预览），由 `qa_inspector.py` 审计 `interrupt_budget`。
- **`--interaction-mode autopilot`**（极速直出 / CI 批跑）：按预设与 Brief 自动推进，配合 `--non-interactive` 或环境变量 `SVS_NON_INTERACTIVE=1` 走无阻塞静默执行。

### 视觉前置新动作（`--mode storyboard` / `--mode hook-sample`）
- **`--mode plan-only`**：静默备料后产出大白话确认单 `00_confirm_plan.md`（含缺镜提醒与耗时预估）并顺带生成 2×2 风格视觉对比卡 `00_style_menu_card.jpg`。
- **`--mode storyboard`**：跑通前置步骤至 `04_edl.json` 后调用 `scripts/storyboard_sheet.py`，2 秒内产出 6~9 格高清拼图 `04_storyboard_sheet.jpg` 与大白话清单 `04_storyboard.md`，绝不触发耗时全片渲染。
- **`--mode hook-sample --hook-sample-sec 6.0`**：前置产物就绪后调用 `scripts/render_mp4.py --hook-sample --duration-sec 6.0`，快速渲染开头 3~12 秒 100% 真效果微试样（`09_hook_sample.mp4` + `09_hook_sample.json`，含真实调色、阴影字幕、花字与混音）。
- **`--mode lock-preview`**：低清节奏预览（用于快速听声音和核对切镜节奏，**不含最终调色、花字与小窗包装**，展示给用户前必须透明告知）。拍板后可 `workflow_guard.py lock --pipeline-dir <dir>` 上锁，再按需执行 `--mode render-locked`、`--mode reedit-visuals` 或 `--mode relock-voice`。

---

## 二、 协作沟通单、选风格与阶段守卫 CLI

### 1. 6 锚点创作目标沟通单与账号常驻偏好（`scripts/creative_brief.py`）
```bash
# 保存 00_creative_brief.json 与大白话版 00_创作沟通单.md，并沉淀账号长期偏好
python3 scripts/creative_brief.py save --pipeline-dir <项目>/pipeline --account-dir <账号目录> --goal store_leads --audience "周边 3 公里图省心的家庭客" --tone casual_chat --duration-band 35-60s --face-mode mixed_broll --platform douyin --taboo "不要花字" --save-account-prefs

# 查看当前项目沟通单（加 --json 输出结构化数据）
python3 scripts/creative_brief.py show --pipeline-dir <项目>/pipeline

# 新项目自动从账号常驻偏好（account_creative_prefs.json）回填
python3 scripts/creative_brief.py prefill --account-dir <账号目录> --pipeline-dir <新项目>/pipeline
```

### 2. 看图选风格与 6~9 格图文故事板（`scripts/apply_style_spectrum.py` & `scripts/storyboard_sheet.py`）
```bash
# 现算 3~4 款大白话点单 + 生成纯 Pillow 2×2 高清对比卡（按 Brief 语气置顶选 A）
python3 scripts/apply_style_spectrum.py --menu store --menu-card <项目>/pipeline/00_style_menu_card.jpg --brief <项目>/pipeline/00_creative_brief.json
python3 scripts/apply_style_spectrum.py --menu creator --has-aroll no --menu-card <项目>/pipeline/00_style_menu_card.jpg

# 无实拍/动效卡片选风：生成 2×2 真渲染物理材质对比卡 + 检索 99 款美学契约与本地自建风格
python3 scripts/apply_style_spectrum.py --opuscar-menu-card <项目>/pipeline/00_opuscar_menu_card.jpg --topic "<话题>" --brief <项目>/pipeline/00_creative_brief.json
python3 scripts/apply_style_spectrum.py --opuscar-search "<关键词>" --json

# 仅换包装样式保留已有镜头排布与花字文案（维护/排查看全表用 --list）
python3 scripts/apply_style_spectrum.py --style-id style_01 --apply-pipeline <项目>/pipeline --apply-full --keep-edl
python3 scripts/apply_style_spectrum.py --style-id style_01 --export-hyperframes <out_dir>
python3 scripts/apply_style_spectrum.py --list [--has-aroll no]

# 单独生成 6~9 格图文分镜故事板
python3 scripts/storyboard_sheet.py --pipeline-dir <项目>/pipeline --max-panels 9

# 单独渲染开头 6 秒 100% 真效果微试样
python3 scripts/render_mp4.py --pipeline-dir <项目>/pipeline --hook-sample --duration-sec 6.0
```

### 3. 工作流守卫与进度状态（`scripts/workflow_guard.py`）
```bash
python3 scripts/workflow_guard.py status --pipeline-dir <项目>/pipeline [--user-type <类型>] [--track <store|creator>]
python3 scripts/workflow_guard.py set-mode --pipeline-dir <项目>/pipeline --mode guided
python3 scripts/workflow_guard.py set-stage --pipeline-dir <项目>/pipeline --stage storyboard --note "开始看分镜故事板"
python3 scripts/workflow_guard.py record-discussion --pipeline-dir <项目>/pipeline --stage scripting --summary "讨论了开场第一句" --decision "保留真实价格对比"
python3 scripts/workflow_guard.py confirm-plan --pipeline-dir <项目>/pipeline --note "用户确认文案与镜头方案"
python3 scripts/workflow_guard.py exclude-shot --pipeline-dir <项目>/pipeline --filename clip_02.mp4 --start-sec 3.0 --end-sec 7.5 --reason "画面抖动标废"
python3 scripts/workflow_guard.py lock --pipeline-dir <项目>/pipeline
```

---

## 三、 后台静默备料硬引擎（转写 / 看图识镜 / 文案顺稿）

### 1. 转写：SenseVoice 是主引擎，Whisper 只是兜底
不是偏好问题，实测速度与方言准确率差距超过 20 倍：

| 引擎 | 同一段 54.9 秒粤语口播 | 实测结果 |
| :--- | :--- | :--- |
| SenseVoice int8（默认） | **1.1 秒** | 自动判出 `<\|yue\|>`，字面准确 |
| faster-whisper medium | 52 秒 | 被 `language=zh` 按住当普通话听，金湾→今晚 |
| faster-whisper small | 26 秒 | 同一句复读 4 遍 |

```bash
python3 scripts/asr_sensevoice.py <某段.wav> --tokens   # 自检模型是否就绪及字级时间戳
```
模型（约 240 MB，`model.int8.onnx` + `tokens.txt`）放在以下任一位置即可识别：`~/.short-video-studio/models/`、`~/.coli/models/`、`<skill>/vendor/models/`。显式传入 `--asr-engine sensevoice` 且缺模型时直接报错，**绝不静默降级**。

### 2. 看画面：抽密帧 + 大模型多模态看拼图（严禁本地分类器冒充）
```bash
# ① 自动抽帧拼 48 格大图（左上角标「段序号-帧序号」）
python3 scripts/tag_frames.py --input-dir <素材目录> --out <pipeline>/vision --engine agent --frames-per-clip 4 --exclude-dirs 口播
# ② Agent 多模态读 vision/grids/grid_*.jpg，将结构化判定写入 <pipeline>/vision/00_vision_labels.json
# ③ 立即落库并生成 00_visual_index.json
python3 scripts/tag_frames.py --apply --out <pipeline>/vision
```
判定未写回时，`00_confirm_plan.md` 的「画面依据」一栏会明写「大模型还没判、选画面只能靠文件名」，绝不假装看过画面；Agent 在后台完成 ①→②→③ 后可彻底消除 `BrollSemanticGateError` 裸抛。

### 3. 文案顺稿：逐字原话必须先清理口癖与重拍再呈现给用户
SenseVoice 保留逐字原话（口癖、半截句、同一句 4 次重拍、现场口令「三二一组」），实测 96 句中可直接成片的往往只有 20 出头：
```bash
python3 scripts/script_polish.py --pipeline-dir <pipeline> --tasks
# Agent 整理写 02b_polish_labels.json：去口癖/重拍、合并被停顿切碎的半句、补标点；不改事实、方言保持原汁原味；听不准的写入 note 绝不乱猜
python3 scripts/script_polish.py --pipeline-dir <pipeline> --apply   # 产出 02c_script_final.json
```
整理后的 `02c_script_final.json` 是确认单、字幕与剪辑共同读取的唯一成稿；`--no-polish` 可关（不建议）。

### 4. 按背景资料与术语表自动纠偏转写（`scripts/asr_glossary.py`）
针对店名、人名、品牌词与行业黑话容易被同音误听的问题，系统按优先级自动读取 `<pipeline>/` → `<project_dir>/` → `<原始素材目录>/` 下的以下文件（纯本地、零联网）：

| 文件 | 作用 |
| :--- | :--- |
| `背景资料.md` / `背景资料.txt` | 自由文本，取前 400 字拼入语音识别提示词，提前告知上下文专有名词 |
| `术语表.txt` / `terms.txt` | 一行一个专有名词；支持 `错词 => 正词` 硬映射；`#` 开头为注释 |
| `glossary.json` | 结构化写法：`{"terms": ["羊排"], "replacements": {"碳火": "炭火"}}` |

转写后严格执行可证明替换：**3 字及以上**仅差一字且共有字 ≥ 2/3 时替换；**2 字词**必须整词同音（依托 `pypinyin`）或显式 `=>` 映射才改，绝不盲改普通词语。每次替换均写入 `02_transcript.json` 的 `asr_corrections` 字段备查。

---

## 四、 三入口专项命令（含一手原材、单集聚焦与代码制片）

### 1. 一手原始材料接入与口播稿体检
有同行评论、客服记录、门店凭证或口播初稿时优先运行；`00_raw_intel.json` 自动透传至选镜、关键词高亮、花字提炼与封面：
```bash
python3 scripts/raw_intel_ingest.py --comments-file <评论或客服导出.txt> --proof-dir <实拍凭证目录> --script-json <脚本.json> --track <store|creator> --output <项目目录>/pipeline/00_raw_intel.json
```
仅在核实来自真实客户导出时加 `--verified-customer-export`；价格、数据与实拍承诺可用 `--sources-json` 关联原件，数据结构见 [pipeline-schemas.md](pipeline-schemas.md)。

### 2. 入口 1：从零策划实拍（默认单集聚焦 + 按需 4 周日历 + 手机拍摄卡）
```bash
# 单集聚焦模式（默认推荐：先出 3 个差异化选题 A/B/C，选定 1 条后再只出该集口播与拍摄卡）
python3 scripts/plan_account_calendar.py --pipeline-dir <项目>/pipeline --track <store|creator> --industry <general|catering|auto_repair> --offer "<主打卖点>" --single-episode --brief <项目>/pipeline/00_creative_brief.json
python3 scripts/plan_account_calendar.py --pipeline-dir <项目>/pipeline --track <store|creator> --single-episode --pick A --brief <项目>/pipeline/00_creative_brief.json

# 通过 run_pipeline.py 一键从零启动（加 --single-episode 走单集聚焦，不加则生成 4 周完整排期）
python3 scripts/run_pipeline.py \
  --account <账号> --entry new --track <store|creator> \
  --industry <general|catering|auto_repair> --stage <1|2|3> \
  --offer "<主打卖点>" --topic "<首轮话题>" --single-episode

# 单独生成带 SVG 构图示意的手机拍摄卡（支持 --audio-events 按配音反定每镜时长）
python3 scripts/generate_shot_card.py --output <项目目录>/shot_card.md --title "<选题>" --track <store|creator> --industry catering

# 缺镜头时调用 7 种修辞同构代码补镜（--backend auto|html|pillow）
python3 scripts/generate_code_broll.py --output <补镜.mp4> --mode <kinetic_text|data_chart|flow_diagram|proportion|day_night|chips|versus> --register warm_food --backend auto --title "<标题>" --items-json '<JSON>'
```

### 3. 入口 2：带实拍素材盘点
```bash
python3 scripts/inventory_media.py --input-dir <原素材目录> --output <项目目录>/pipeline/00_inventory.json --track <store|creator>
```

### 4. 入口 3：代码制片、知识讲解动画、物理材质导演引擎与口播增强套件
编码前必读 [code-video-methodology.md](code-video-methodology.md) 及对应工艺手册（[opuscar-director-craft.md](opuscar-director-craft.md) / [knowledge-animation-craft.md](knowledge-animation-craft.md) / [motion-broll-and-subtitles.md](motion-broll-and-subtitles.md) / [script-craft-and-platforms.md](script-craft-and-platforms.md)）。
- **内容驱动知识讲解动画（严禁无关占位图）**：`--mode knowledge-animation` 必须按台词知识内容分幕驱动 8 类可视化组件（数字卡 / 价格柱状对比 / 左右反差 / 流程机制 / 占比环图 / 趋势折线 / 场景价目卡片 / 精排片名卡）或手写 `custom_scenes.js`，严禁出现与主题无关的星球/太空占位元素。支持「无配音字幕即旁白」与「配音同步」双模式 + `16x9/9x16/1x1/3x4` 画幅 + 商业字体注入 + 配乐/拟音混音 + 双比例 4K 代码封面 + 分平台发布文案包；加 `--visual-engine opuscar --opuscar-style <slug>` 可升级至连续摄影机物理材质舞台、三帧实码预审（`--style-frames-only`）、离线物理建模音景四分轨与 HyperFrames + 剪映原生双端可编辑工程导出：
  ```bash
  python3 scripts/run_pipeline.py \
    --account <账号> --workspace-root <工作区> --track creator \
    --mode knowledge-animation --anim-title "<片名>" --anim-idea "<核心反常识命题>" \
    --anim-ratio <16x9|9x16|1x1|3x4> --anim-font-mode <sans|serif>

  # 物理材质引擎（先加 --style-frames-only 出构想单与三帧实码预审，确认后去掉开关直出全片与双端工程）
  python3 scripts/run_pipeline.py \
    --account <账号> --workspace-root <工作区> --track creator \
    --mode knowledge-animation --anim-title "<片名>" --anim-idea "<核心命题>" \
    --anim-ratio 9x16 --visual-engine opuscar --opuscar-style ink-wash --style-frames-only
  ```
- **多卡片图解与产品演示规约闭环（支持 `--visual-engine opuscar` 连续材质舞台）**：
  ```bash
  python3 scripts/code_video_spec.py --init-spec --title "<标题>" --one-idea "<核心命题>" --out-dir <pipeline目录> --visual-engine opuscar --opuscar-style blueprint
  python3 scripts/code_video_spec.py --validate-spec <pipeline目录>/00_code_spec.json
  python3 scripts/generate_code_broll.py --spec-json <pipeline目录>/00_code_spec.json --visual-engine opuscar --opuscar-style blueprint --continuous-stage --slice-dir <pipeline目录>/01_code_scenes --readcheck
  python3 scripts/run_pipeline.py \
    --account <账号> --workspace-root <工作区> --track <store|creator> \
    --mode code-video --code-spec <pipeline目录>/00_code_spec.json \
    --script-json <台词JSON> --style-id <store→style_01，creator→style_11> --visual-engine opuscar --opuscar-style blueprint
  ```
- **物理材质导演、BYOL 桥接、离线物理声音与无框卡片底层速查**（详见 [opuscar-director-craft.md](opuscar-director-craft.md)）：
  ```bash
  # 99 款美学契约离线索引与 BYOL / Tier 2 探测
  python3 scripts/opuscar_bridge.py --status
  python3 scripts/opuscar_bridge.py --recommend --topic "<话题>" --tone "<语气>" --limit 4
  python3 scripts/opuscar_bridge.py --search "<关键词>" --json
  python3 scripts/opuscar_bridge.py --resolve ink-wash --json

  # 导演构想单、反 PPT 硬检与三帧实码预审
  python3 scripts/director_treatment.py build --topic "<话题>" --style ink-wash --out-dir <pipeline目录>
  python3 scripts/director_treatment.py audit --treatment <pipeline目录>/00_treatment.json --readcheck-json <work>/readcheck.json
  python3 scripts/director_treatment.py style-frames --project-dir <动画目录> --treatment <pipeline目录>/00_treatment.json --out-png <pipeline目录>/00_style_frames_3up.png --size 1080x1920

  # 知识动画物理材质单步执行与双端可编辑导出
  python3 scripts/knowledge_animator.py init --project-dir <动画目录> --title "<片名>" --one-idea "<命题>" --ratio 9x16 --engine opuscar --style ink-wash
  python3 scripts/knowledge_animator.py render-opuscar --project-dir <动画目录> --treatment <pipeline目录>/00_treatment.json --ratio 9x16 --workers 2 --film-grain auto
  python3 scripts/knowledge_animator.py export-editables --project-dir <动画目录> --video <成片.mp4> --treatment <pipeline目录>/00_treatment.json --stems-dir <四分轨目录>
  python3 scripts/knowledge_animator.py audit --video <成片.mp4> --surface-tone paper --cadence-fps 12 --readcheck-json <readcheck.json>

  # 离线物理建模乐器、0ms 物质拟音与真峰安全母带
  python3 scripts/physical_audio_engine.py --status
  python3 scripts/physical_audio_engine.py --events <events.json> --material ink_wash_paper --dur 12 --out-dir <audio_out> --master

  # 实拍共创模式叠加无框物理材质透明卡片与 0ms 物质拟音（仅 editorial 且非 style_01/02/03/17 生效，replica 强制忽略）
  python3 scripts/run_pipeline.py --account <账号> --raw-dir <原素材目录> --track creator --mode full --creative-mode editorial --style-id style_11 --card-renderer opuscar --opuscar-style watercolor
  ```
- **口播增强套件**：`scripts/step2_transcribe.py`（语音能量岛定界 + 成片滑窗重说复查）→ `scripts/step4_build_edl.py`（动态讲解窗口 + 真双源圆环画中画）→ `scripts/step5_subtitles.py`（词边界 DP 断句 + `terms.txt` 保护词 + 双层柔和阴影 ASS/SRT + `05_subtitle_check.txt`）→ `scripts/synth_motion_sfx.py`（15 种无版权动效拟音峰值对齐）→ `scripts/step9_title_cover.py --code-cover-4k`（分平台文案包 `09_publish_copy_pack.md` + 360px 信息流小图预览 + 16:9/3:4 4K 封面）→ `scripts/subset_fonts.py`（按用字子集化压缩字体）。

---

## 五、 双模式分治、风格锁与按源接线

- **`editorial`（默认共创模式：`--creative-mode editorial` / `--preset editorial` / `--preset quick`）**：所选 `style_XX` 作为**视觉品牌 Design Tokens**（字族、阴影/描边规范、主色与关键词色、安全区）由 `scripts/style_lock.py` 守住基准；镜长、B-roll 占比、花字数量遵循元素因果软边界（[element-causality.md](element-causality.md) 与 `assets/style_spectrum/style_trigger_rules_visual.json`）及 `00_creative_brief.json` 雷区；默认启用克制物理拟音（`--sfx-mode editorial`）与减法混音（`--mix-profile auto` 自动匹配 `editorial`）；`--preset quick` 默认直出 MP4（`--exports mp4`）。
- **`replica`（1:1 复刻模式：`--creative-mode replica` / `--preset replica`）**：全维度 100% 硬锁源草稿参数（字号、关键词倍数、主色/重点色、描边/阴影、底框、纵向位置、每行字数、B-roll 占比、画中画构图、转场恒为硬切、巨字条数、花字密度、调色与 LUT），自动保持原草稿 `legacy` 音效与混音契约。未经用户同意禁止修改任何一项；征得同意后必须留痕豁免，否则 `run_pipeline.py` 退出码 3 阻断、`qa_inspector.py` 的 `style_lock_intact` 判 FAIL：
  ```bash
  python3 scripts/style_lock.py --pipeline-dir <项目>/pipeline
  python3 scripts/style_lock.py --pipeline-dir <项目>/pipeline --waive subtitles.font_size --reason "用户说字太小"
  python3 scripts/style_lock.py --pipeline-dir <项目>/pipeline --clear-waiver
  ```
- **按源接线（像素/听感级 1:1 可选放置路径）**：代码自动优先命中并在产物中标注：
  1. 字体：`assets/style_spectrum/fonts/<style_id>/`（文件名含源字体族名，命中后 `05_subtitles.json` 记 `font_exact_match: true`，否则回落免费可商用替代并提示放置路径）；
  2. BGM：`assets/sound_vibe/user/<style_id>/`（文件名含源曲名）；
  3. 音效：`assets/sound_vibe/user/<style_id>/<role>.(wav|mp3|m4a)`（`role` 取 `transition/accent/ui/receipt`，命中记入 `user_original_sfx_roles`）。

---

## 六、 历史排障纠偏与核心工程机制

- **字幕是「阴影」不是「描边」（2026-11-23 实测纠正）**：解密草稿中 24 套字幕共 2945 个文字样式，**真描边仅 5.6%，阴影占 75.7%**；24 套中 23 套是「白/彩字 + 向右下偏移 14–20px 的半透明黑影」，`style_08` 无阴影；24 套共 1636 个花字样式中**真描边 0 个**。早期因误把剪映面板 `border_width` 默认 0.08 乘 5 画上 5px 黑边导致 `style_01` 失真。现 `subtitle_spec` 与 `flower_text_spec` 的 `stroke_mode` / `stroke_width` / `shadow` / `shadow_color` / `shadow_offset` / `shadow_blur_px` 全部源自 `forensic/text_style_truth.json`（由 `dev_tools/measure_text_style_truth.py` 从 `styles[].strokes` / `styles[].shadows` 实测）。**严禁凭手感私加描边或把阴影改成描边。**
- **过程文件严格隔离（2026-11-23 实测纠正）**：默认写 `~/.short-video-studio/workspaces/accounts/<account_slug>/projects/<project_id>/`（可用 `--workspace-root` 或 `SVS_WORKSPACE_ROOT` 覆盖）；沙箱受限时自动回落 `<素材目录>/_SVS工作区/`，所有 `pipeline/ state/ out/` 集中在内，**原素材目录根目录零污染**（`素材说明.txt` 填空骨架也写入 `_SVS工作区/素材说明_待填写.txt`，确需贴近素材存放须显式传 `--notes-out`）。Windows 首次运行避开 C 盘并持久化至 `~/.short-video-studio/config.json`；同账号跨项目通过内容指纹 + 硬链接零冗余复用已归一素材。
- **真居中对称字幕铁律**：MP4、剪映、HyperFrames 与白盒/黑盒质检四端锁死 `X = 540px` 正中对称带 `[220, 860]`（宽 `640px`）与 `Y = 1310px` 基准（自动 7 点避脸），绝不左偏或右撞点赞栏，详规见 [platform-safe-zones.md](platform-safe-zones.md)。
- **调色与画面特效只认源草稿真值**：三段曲线按「源分位→目标分位」直连（`black_lift` 抬黑位），闭环校准最多 5 轮、判据为**特效之前**的 p05/p50/p95；`dev_tools/verify_grade_calibration.py` 要求自校与中性迁移残差 ≤12 级。画面特效仅在源 `effect` 轨存在时启用：24 套中仅 `style_02/04/08/15/17/20/21` 有（暗角/怀旧边框/不规则黑框/荧幕噪点/颤抖/聚光灯/模糊），其余 17 套零特效，且严格限定在源 `window` 时间窗内；真值源自 `forensic/effect_usage.json`（`dev_tools/build_effect_usage.py` 生成），漂移由 `dev_tools/verify_style_parity.py` 拦截。聚光灯使用 `geq` 径向遮罩真挖亮圈。人眼抽查可跑 `dev_tools/render_style_feature_sheet.py` 出 5 格特性图。
- **画中画按真草稿几何渲染**：24 套均有叠加视频轨（1–9 条），库中 `pip_composition_spec` 统一为 `geometry_pip_*`，几何来自 `forensic/pip_usage.json`（`clip.transform` / `uniform_scale` / `materials.videos.matting`）。单源走推近或缩窗、双源将副素材摆至真值窗口并加描边；`render_profile.json` 的 `pip_geometry.windows_unrealized` 诚实记录缺少第二路素材的镜数。
- **B-roll 语义对位与人脸中心取景**：`scripts/broll_semantics.py` 离线概念桥把台词与素材线索概念化比对，零依据记 0 分并输出 `sem_match`（verdict + basis）；线索来源包括多模态 `00_visual_index.json`、中文文件/目录名、画面 OCR 与 `素材说明.txt`，无依据标 `none` 不许假配。`scripts/face_framing.py` 抽 3 帧用 Apple Vision 取最大人脸中位作锚点（横向正中、纵向窗高 44%，大特写自动向中收，脸过大先退远再裁并贴边钳位），写进 `04_edl.json`（`face_anchor`/`secondary_face_anchor`/`face_framing`），渲染、封面、导出共用一份依据；无人脸时回落居中并明写 `no_face_center_crop`。
- **真实物理音景与双源总导演闭环**：实拍采用 `assets/sound_vibe/` CC0 真实录制乐段（波形校准真实起拍）与物理音效，支持开场→正文双段配乐切换、特写镜现场动作声轻混（`-10dB`）及三轨防削波总线控制（`-14.0 ±1.5 LUFS`、真峰值 `≤ -0.5 dBTP`）；可按需启用大模型总导演闭环：先读 `assets/style_spectrum/playbooks/<style_id>.md` 与 `assets/style_spectrum/common_editing_grammar.md`，按以下步骤运行：
  - 任务包生成与核查：`python3 scripts/director_plan.py build-tasks --pipeline-dir <pipeline目录> --style-id <style_id>`（输出声学表与 `03b_director_prompt.md`），编排 `03b_director_plan.json` 后跑 `python3 scripts/director_plan.py apply-plan` 核查；
  - 带总谱出片：`python3 scripts/run_pipeline.py --director-plan <03b_director_plan.json>`。`style_02` 采用统一现代粗黑体单层一体化舞台（L1/L2/L3 标尺、0 复读、8 大复合排版原语与 `jump_closeup` 锁眼硬切特写）。
- **内置 `gbro-cover-design` 封面技能 + `audio-tools` 声音子技能套件**：
  - 完整内置 `subskills/gbro-cover-design/SKILL.md`。检测到 `PI_PROVIDER=cola`、`COLA_ACCOUNT_DIR` 或任一 `COLA_*` 环境变量（或显式传 `--agent cola`）时，`scripts/step9_title_cover.py` 自动从 A-roll 筛选五官最清晰自然帧保存为 `09_host_face_ref.png` 作为图 1 垫图，并产出 `09_gbro_cover_prompt.md` 与 `09_gbro_cover_handoff.json`，直接衔接生成 3:4 爆款真人封面。
  - 随主技能分发 `subskills/audio-tools/README.md`（包含 `audio-mixing` 多轨混音、`sfx-sources` 免版权音效检索、`procedural-audio` 离线程序化声音），全仓短视频成片统一对齐 `-14.0 ±1.5 LUFS`、真峰值 `≤ -0.5 dBTP` 硬门禁（母带 WAV 预留 `≤ -1.7 dBTP` 防 AAC 真峰回抬）。
- **片尾防断尾收口与台词五格体检（`scripts/ending_plan.py`）**：现成素材末句常停在半截事实上。`step6` 自动执行三件事：① 评估末三句落 `closed` / `soft` / `none` 三档并原样引出未说完的末句；② 确实未收住且未传 `--no-flower-text` 时，在片尾挂 1.4–2.2 秒克制转化尾卡（用账号店名、城市、主打服务填实，不写“点赞关注”空话，标记 `deviation_from_style_source: true` 可删）；③ 对照五格结构（开篇钩子 / 细节展示 / 人格化表达 / 价值说明 / 转化指令）点名缺格，并将三句候选收尾词写入 `09_publish_copy_pack.md` 供下次拍摄参考。`qa_inspector.py` 同步校验 `ending_complete`（`PASS / WARN / FAIL`）。
- **合规门禁与诚实基线**：`scripts/compliance_guard.py` 拦截广告法 `must` 级违禁词（排除「最近/最后/最怕/第一口」零误杀），配音模式温和改写，**真人口播模式整句弃用并留痕**（禁止仅改字幕遮掩原声）；`warn` 级支持账号 `compliance_whitelist.json` 凭证核销。未导入真实客户记录时诚实声明「未经真实顾客提问验证」；复盘样本不足前绝不盲调参数。
- **iPhone 杜比视界 Profile 8.4 原生还原、APAC 音轨绕过与实拍防串音硬护栏（2026-12-05 实战回灌）**：
  - **杜比视界（DOVI Profile 8.4 / HLG + RPU）**：`step1_normalize.py` 自动探测视频流 Dolby Vision 元数据；macOS 优先按源码哈希按需编译内置 `scripts/avf_dovi_to_sdr.swift`（缓存至 `~/.short-video-studio/bin/`，零仓库二进制污染），走 Apple AVFoundation / ColorSync 10-bit SDR BT.709 解码并内置 **5 帧 RPU 预热**防首帧闪色，根治静态 HLG LUT 吹爆人物肤色发白问题；非 macOS 自动优雅降级至 `zscale + tonemap=bt2390`（可设 `SVS_DISABLE_AVF_DOVI=1` 强制走降级路径）。
  - **Apple APAC 空间音轨绕过**：`common.pick_preferred_audio_stream(meta)` 自动跳过 iPhone 录制的 `apple_apac` 专有空间音轨并优先选择标准双声道 AAC/PCM 流，`inventory_media.py`、`step1_normalize.py`、`run_pipeline.py` 全链路复用。
  - **B-roll 现场人声闲聊拦截**：`step8_mix_audio.py` 先尊重 `00_visual_index.json` / EDL 的 `talking_face_detected=true` 与 `has_usable_nat_sound=false` 禁混标记，再由 `assess_nat_sound_quality()` 结合 300–3400Hz 语音频带集中度与 2–8Hz 音节包络调制识别背景人声对话（`speech_chatter_detected`）拦截防串音；视觉建库阶段亦建议扫出 `talking_face_detected=true` 片段，防止漏掉被文件名掩盖的现场口播素材。
  - **剪映原生草稿防旧媒体残留**：`export_jianying_native.py` 导出时比对源文件大小与 SHA-256 强制覆盖过期同名素材、清理不再被引用的历史残留文件，并在 `jianying_native_status.json` 记录 `media_integrity`（`missing_media` / `stale_media` / `removed_orphans`）。
  - **发布文案零 MUST 与节奏口径统一**：`step9_title_cover.py` 对自动生成的 `09_publish_copy_pack.md/.json` 接入 `compliance_guard` 兜底净化并过滤空泛时间/虚词锚点；`step4_build_edl.py` L3465 补全统计全片所有非 A-roll 时长防贪心吞主讲；`qa_inspector.py` 与 `step4` 共享 `calm_pacing` 前 3 秒刀数口径与动宾代词/顶真豁免边界。

---

## 七、 独立导出、质检、多模态审片回执与发布复盘

### 1. 两条剪映工程路线、HyperFrames 导出与双层质检
- **`scripts/export_jianying.py`（烘焙版）**：FCPXML + 透明 PNG 图层（`export_kind: baked_interchange`、`text_editable: false`，文字不可改）。
- **`scripts/export_jianying_native.py`（原生草稿）**：`draft_content.json` + `draft_meta_info.json` + 相对路径素材，字幕与花字为真文字素材，保留源 `source_font_family` 与实测版式，可用 `dev_tools/verify_native_draft.py` 逐键自证。
- **独立运行命令**：
  ```bash
  python3 scripts/export_jianying.py --pipeline-dir <pipeline目录>
  python3 scripts/export_jianying_native.py --pipeline-dir <pipeline目录>
  python3 scripts/export_hyperframes.py --pipeline-dir <pipeline目录>
  python3 scripts/export_otio.py --pipeline-dir <pipeline目录> --out <pipeline目录>/timeline.otio
  python3 scripts/qa_inspector.py --pipeline-dir <pipeline目录> [--sync-window <起秒> <止秒>] [--strict-asr]
  ```
- **双层质检与取证包**：`scripts/qa_inspector.py` + `scripts/independent_verifier.py` 执行白盒契约（含模式感知 `interrupt_budget`）+ 单遍解码黑盒校验（540px OCR 居中、单框 WCAG、BT.709 肤色、切点像素跳变、SFX 5ms 起音校准、本地 Whisper 盲听、`jianying_native` 离线校验、商业授权清查），并生成《独立盲审取证包》（`10_blind_review_pack.md` + `10_action_strips.jpg`）。

### 2. 多模态完整看片回执与人工终审签字
出片收尾自动生成轻量审片版 `out/10_audit_preview.mp4`（约 1.8–3 MB）与 `out/10_multimodal_audit.md`。交付前 Agent 必须从 `00:00` 到片尾**完整观看并聆听**，逐项核过 5 红线（`same_scene_consistency` / `lip_sync_authenticity` / `text_visual_emotion_match` / `frame_cleanliness` / `pacing_matches_theme`），写入 `10_multimodal_audit.json`（自动绑定 `output_final.mp4` SHA-256）后再签字；存在 `10_audit_preview.mp4` 或传 `--require-multimodal-audit` 时，`approve-final` 强制校验 5 红线全绿与指纹一致：
```bash
python3 scripts/workflow_guard.py record-audit --pipeline-dir <pipeline目录> --auditor "<审片模型或审片人>" --redlines-json <五红线JSON路径或内联JSON>
python3 scripts/workflow_guard.py approve-final --pipeline-dir <pipeline目录> [--reviewed <ID>] --note "<实查结果>"
python3 scripts/workflow_guard.py verify-out --out-dir <out目录>
```
风格复刻场景可用 `workflow_guard.py replication-diff` 跑洁净室防抄袭与乱序盲测。

### 3. 发布复盘与对照实验闭环（`scripts/content_log_review.py`）
发片 48 小时后记录分子/分母快照（支持 `retention_3s`、`completion_rate`、`inquiry_rate`、`store_visit_rate`、`follow_rate` 与 `drop_off_sec` + `edl_path` 镜头归因）：
```bash
python3 scripts/content_log_review.py --account <账号> --track <store|creator> --add-json '<快照JSON>'
python3 scripts/content_log_review.py --account <账号> --track <store|creator> --register-plan <plan.json>
python3 scripts/content_log_review.py --account <账号> --track <store|creator> --replay-plan <plan.json>
python3 scripts/content_log_review.py --account <账号> --track <store|creator> --activate-candidate <candidate_id>
```
启用后在制作命令加 `--platform <平台名>` 生效，旧配置自动归档至 `profile_history/`。

---

## 八、 24 套风格库精确分组与环境初始化

已内置 **24 套风格**（`style_01` ~ `style_24`，24/24 解密自真实剪映主稿，每套带 `source_hash`；由 `dev_tools/build_style_library_v4.py` 推导、`dev_tools/verify_style_parity.py` 逐字段校验 24/24 PASS）、**28 套字幕模板**、**5 大包装流派**、**4 大共享剪辑规则字典** 与 **5 款随仓内置开源商用字体**（授权清单见 [assets-attribution.md](assets-attribution.md)，大白话选用指南见 [../assets/style_spectrum/STYLE_SPECTRUM_REPORT.md](../assets/style_spectrum/STYLE_SPECTRUM_REPORT.md)）：

- **门店获客组（`store` 轨，9 套，全局/门店默认 `style_01`）**：
  - `style_01`（默认：全屏实景出镜、中下部错落斜标开场、居中无底框双色暖黄重点字、双段配乐与 `-10dB` 现场真声）、`style_04`（清冷奶油极简宋体）、`style_07`（真轮廓白边手撕抠像）、`style_13`（上圆角画框+下纯黑留白）、`style_17`（暖金双格对比）、`style_18`（户外探盘 3D 金属立体大字）、`style_20`（暖木水墨古字典体大字）、`style_21`（门店细节高密快切，不露脸可选）、`style_23`（慢调空镜微纪录，不露脸可选）。
- **个人账号组（`creator` 轨，15 套，默认 `style_11`）**：
  - `style_11`（默认：自然通透无底框大字+柔和投影）、`style_02`（暗灰底框单层舞台极速跳剪）、`style_03`（暗调沉稳+深红底巨型大字）、`style_05`（人物抠像压身后亮黄巨字+居中矩形画框）、`style_06`（纯黑拍立得毛笔手写金句，可选不出镜）、`style_08`（专家长镜一镜到底+方角标题）、`style_09`（纯黑纪实双格证据窗+左下圆头像）、`style_10`（全屏高频推拉微距+天蓝高亮）、`style_12`（顶置双色悬念大标）、`style_14`（纯黑居中聚光圆窗）、`style_15`（弹性双色大字花字流）、`style_16`（羽化分屏书摘三格金句，可选不出镜）、`style_19`（抠像叠加冷峻数据新闻背景）、`style_22`（顶横幅+全宽案例轮播，不露脸可选）、`style_24`（全程不露脸高密快切+炸裂金句）。
- **口径说明**：24 套源草稿转场数均为 0，默认硬切；B-roll 占比为风格先验，运行时按素材与 Brief 自适应；字体按 `source_font_family` 声明，缺源字体时回落替代并标 `exact_1to1=false`。

首次部署、排查依赖/无头浏览器，或一键拉取 3 套轻量音频 ONNX 增强模型（DPDFNet2/GTCRN 人声增强 + DNSMOS P.835 质检）、SenseVoice 转写模型及可选 Tier 2 扩展（3D / 真实乐器采样支持）时运行：
```bash
python3 scripts/check_and_setup.py --init-fonts --init-assets --install-deps --init-browser --download-audio-models --download-sensevoice
# 可选 Tier 2 扩展（不装也能 100% 离线使用 6 套内置物理材质合成器与物理建模乐器）
python3 scripts/check_and_setup.py --install-3d --install-sampler
```

---

## 九、 跨平台能力边界与一键体检（`scripts/platform_probe.py`）

核心渲染、字幕、调色、混音与多端导出全平台可跑；依赖 Apple Vision 的三项感知能力（本地 OCR / 人脸锚点构图 / 人像前景抠像）在非 macOS 平台上自动**优雅降级**（成片照出不崩溃，构图退回居中，封面不自动选脸，对应三项黑盒质检转人工确认）：

```bash
python3 scripts/platform_probe.py
```

| 能力 | macOS arm64 | macOS Intel | Windows x64 | Windows arm64 | Linux x64 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 渲染 / 字幕 / 调色 / 混音 | 满血 | 支持（较慢） | 满血 | 支持（需轮子） | 支持（FFmpeg ≥ 5.1） |
| 语音转写（SenseVoice / Whisper） | 满血 | 视轮子 | 满血 | 视轮子（Whisper 多半受限） | 支持（联网装） |
| OCR / 人脸构图 / 人像抠像 | 满血 | 支持 | 优雅降级（居中构图 + 人工核验） | 优雅降级 | 优雅降级 |
| 纯配音 TTS | 支持 | 支持 | 仅 edge-tts（需联网） | 同 | 同 |
| 离线分发包 | 有 | 无 | 有（不含 FFmpeg） | 无 | 无 |
