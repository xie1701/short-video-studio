# 内置资产可商用授权与来源清单 (Assets Attribution)

本清单声明 `short-video-studio/assets/` 与内置生成器产出的全部可商用字体、CC0 背景音乐、物理音效、程序化动效拟音、3D LUT 及代码渲染运行时的版权归属与商业使用许可。

---

## 一、 随仓内置 5 款可商用字体 (`assets/fonts/`)

流水线、28 套字幕模板与知识讲解动画统一优先加载随仓内置的以下 **5 款免费可商用字体**（全部采用 **SIL Open Font License 1.1** 或官方全平台免费商用授权）：

| 随仓字体文件 | 字体名称 | 授权协议 | 来源项目 |
| :--- | :--- | :--- | :--- |
| `assets/fonts/AlimamaShuHeiTi-Bold.otf` | **阿里妈妈数黑体 (Alimama ShuHeiTi)** | 阿里巴巴免费可商用授权 | 阿里妈妈智造字官网发布，全平台免费商用（约 1.0 MB） |
| `assets/fonts/SmileySans-Oblique.ttf` | **得意黑 (Smiley Sans)** | SIL OFL 1.1 | atelier-anchor 开源发布（约 2.5 MB） |
| `assets/fonts/SourceHanSerifCN-Bold.otf` | **思源宋体粗体 (Source Han Serif CN Bold)** | SIL OFL 1.1 | Adobe & Google 开源发布（约 11 MB） |
| `assets/fonts/SourceHanSerifCN-Heavy.otf` | **思源宋体特粗 (Source Han Serif CN Heavy)** | SIL OFL 1.1 | Adobe & Google 开源发布（约 11 MB） |
| `assets/fonts/MaShanZheng-Regular.ttf` | **马善政毛笔楷书 (Ma Shan Zheng)** | SIL OFL 1.1 | Google Fonts 开源毛笔手写体，全平台免费商用（约 5.6 MB） |

> 注：
> 1. 所有导出与 `#22` 质检均通过 `common.is_verified_commercial_font()` **严格拦截无商用授权的系统私有字体（如苹方/华文黑体/微软雅黑）**；若用户本机额外合法安装了思源黑体（Source Han Sans CN / Noto Sans CJK SC，SIL OFL 1.1），系统也会按白名单识别放行（该字体未随仓打包以控制体积）。
> 2. **公开随仓 vs 本机私有挂载隔离**：公开 Skill 仓库与分发包**仅包含上述 5 款免费可商用字体与下述 CC0 公共领域音频**，不包含任何第三方私有字体或源草稿版权曲目。用户在本机复刻或自用时，系统自动探测 `~/.short-video-studio/local_assets/`（支持 `SVS_LOCAL_ASSETS_DIR` 环境变量）下的私有字体与源草稿音频，做到商用合规与本地 1:1 复刻两不误。
> 3. **字体子集化授权说明（`scripts/subset_fonts.py`）**：知识讲解动画与 4K 代码封面通过 `fonttools` 按项目实际用字生成轻量子集用于无头渲染提速；生成子集严格保留原开源字体授权声明，仅随当前项目页面本地使用，不修改字体版权声明。

---

## 二、 CC0 真实录制背景音乐、物理材质音效与程序化动效拟音

### 1. CC0 1.0 真实录制与程序化原创配乐、物理音效 (`assets/sound_vibe/`)
实拍流水线与 24 套风格谱统一采用由 `scripts/vibe_sound.py` 与 `dev_tools/build_sound_packs.py` 管理的 **Creative Commons 0 (CC0 1.0 公共领域)** 免版税可商用素材，全部 24 套风格（`style_01` ~ `style_24`）均随仓自带专属配乐与平铺物理音效，干净新机无需本机额外资产即可 100% 合规出片：
- **BGM（48kHz 立体声 AAC `.m4a` + `_bgm.json` 精准拍点网格）**：
  - 6 套 Freesound CC0 1.0 真实录制 Loop（`style_01`, `style_02`, `style_03`, `style_05`, `style_12`, `style_15`）
  - 18 套随仓原创程序化器乐 CC0 1.0 Loop（`style_04`, `style_06` 情感钢琴 92bpm, `style_07`, `style_08`, `style_09`, `style_10`, `style_11` 博主默认清亮电钢 98bpm, `style_13`, `style_14`, `style_16`, `style_17`, `style_18`, `style_19`, `style_20` 国风五声拨弦, `style_21`, `style_22`, `style_23`, `style_24`），由 `dev_tools/build_sound_packs.py` 按各风格 BPM 与整数小节合成，无任何第三方版权依赖。
- **双段配乐前奏引子（`dual_bgm_structure`）**：由 `scripts/step3_lock_audio.py` 按当前风格优先加载专属 `*_intro.*` 或实时程序化合成 CC0 和声律动引子，严禁跨风格借曲。
- **物理材质 SFX（48kHz 16-bit PCM WAV，平铺于 `assets/sound_vibe/sfx/style_<NN>_<role>.wav`）**：
  - 包含 16 个 Freesound CC0 1.0 真实物理采样 + 由 `dev_tools/build_sound_packs.py` 补充的其余风格专属物理建模材质音效（空气扫频转场、木质共振敲击、键轴/气泡 UI 提示、开场钟琴五度双音、收银小票连击），全部采用 **CC0 1.0 公共领域免版税授权**。

| 代表流派样式 | 随仓 CC0 BGM 来源 (`CC0 1.0`) | 物理材质 SFX 来源 (`CC0 1.0`) |
| :--- | :--- | :--- |
| `style_01`（默认门店爆款风） | `fs:680113` Pop Guitar Loop Thing (120bpm) | `fs:585257` Swoosh-1 / `fs:704935` Wooden Tap / `fs:411462` Bubble Pop |
| `style_02` | `fs:69195` Mix05 90BPM Hip-Hop Loop (90bpm) | `fs:585257` Swoosh-1 / `fs:512389` Bass Impact / `fs:878248` Micro Swish |
| `style_03` | `fs:713517` Perspire Guitar & Piano Loop (110bpm) | `fs:623709` Soft Ambience Swoosh / `fs:369710` Wood Knock / 程序化 CC0 UI & Hook |
| `style_05` | `fs:347815` Warm Breeze Loop (104bpm) | `fs:82379` Paper Flip / 程序化 CC0 物理材质音效 |
| `style_06` | 仓库自产 CC0 情感钢琴 (`style_06_bgm.m4a`, 92bpm，源自 `dev_tools/build_sound_packs.py`；原列 `fs:668907` 替代版) | `fs:676375` Minolta Film Camera Shutter / 程序化 CC0 柔扫转场 |
| `style_11`（博主默认） | 仓库自产 CC0 清亮电钢 Lo-fi (`style_11_bgm.m4a`, 98bpm) | 程序化 CC0 物理材质音效 (`transition` / `accent` / `ui` / `hook`) |
| `style_12` | `fs:629153` Dusty Lofi Melody Loop (75bpm) | `fs:528561` Soft UI Click / 程序化 CC0 物理材质音效 |
| `style_15` | `fs:531463` Waterfall Synth Loop (120bpm) | `fs:378085` Mechanical Key / `fs:217181` Till Receipt Printer / `fs:878248` Micro Swish |
| 其余 16 个编号对应样式 (`04,07..10,13,14,16..24`) | 仓库自产 CC0 1.0 风格定制器乐 Loop (`style_<NN>_bgm.m4a`) | 随仓平铺 CC0 1.0 物理材质音效 (`style_<NN>_<role>.wav`，含 `style_20` `fs:878248` 转场) |

### 2. 无版权程序化动效拟音 (`scripts/synth_motion_sfx.py`)
面向知识讲解动画与动态图解界面转场，内置 **15 种 48kHz 立体声原创数学合成动效拟音**（`whoosh_in`、`whoosh_out`、`swish`、`pop`、`pop_low`、`tick`、`click`、`drag`、`shrink`、`impact`、`riser`、`chime`、`peel`、`stretch`、`glide`），全部由本仓代码实时合成，无任何第三方采样版权负担（CC0 1.0）。

> 注：如果文案流程使用在线 `edge-tts` 或本机语音朗读生成配音，仅面向演示与内部测试；`compliance_guard.py` 会在 `asset_license_manifest.json` 显式输出 `tts_commercial_notice` 告警，正式商业投放前建议替换为真人实拍口播或已采购商用授权语音。

---

## 三、 调色预设 (`17³` 3D LUTs) 与代码/动画运行时

| 资产路径 | 说明 | 来源 | 授权协议 |
| :--- | :--- | :--- | :--- |
| `assets/luts/warm_store.cube`、`clean_creator.cube` | 门店暖调 / 博主清透通用 3D LUT (`17³`) | 仓库维护脚本 `dev_tools/generate_builtin_assets.py` 生成 | **CC0 1.0 可商用** |
| `assets/style_spectrum/luts/style_01.cube` ~ `style_24.cube` | 24 套风格谱色彩映射矩阵 (`17³`) | 基于白盒色彩锚点由 `write_cube_lut` 生成 | **CC0 1.0 可商用** |
| `assets/style_spectrum/style_spectrum_library.json`、`assets/style_spectrum/template_blueprints.json`、`assets/subtitle_templates/templates.json` | 24 套 v3.0 量化风格谱、1:1 模板蓝图与 28 套字幕模板 | 本项目原创结构化配置（100% 绑定随仓开源商用字体，零私有字体） | **MIT / CC0 可商用** |
| `assets/style_spectrum/animation_sfx_pairs.json`、`sfx_intent_taxonomy.json`、`typography_cover_rules.json` | 83 组动画×音效配对、29 类语义音效表、四色排版与 3:4 封面四构图规则 | 公共领域剪辑排版数学与 CC0 音效角色映射 | **MIT / CC0 可商用** |
| `assets/canvas_runtime/stage_clock.js`、`visual_kit.js`、`anim_starter.html`、`cover_4k.html` | 内容驱动知识讲解动画舞台引擎与双比例 4K 代码封面模板 | 本项目原创 Canvas 2D / HTML 代码 | **MIT / CC0 可商用** |
| `assets/opuscar_runtime/`、`assets/opuscar_catalog/styles_index.json` | 6 套内置物理材质合成器（纯离线 WebGL2 运行时）与 99 款美学契约离线元数据索引 | 洁净室实现 + 经筛选的 MIT 元数据子集（详载 [../THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md)） | **MIT License** |
| `assets/opuscar_vendor/`、`scripts/opuscar_audio/` | 确定性缓动、CRT 后处理着色器、阅读时长校验及离线物理建模乐器/拟音内核 | 上游 MIT 授权组件白名单（零上游非 MIT 文档拷贝，详载 [../THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md)） | **MIT License** |
| `subskills/gbro-cover-design/` | 内置 3:4 真人出镜公众号/小红书封面设计技能（Cola 智能体自动联动） | `pyang5166/gbro-cover-design` | **MIT License** |
| `subskills/audio-tools/` | 随主技能分发的声音工程子技能套件（多轨混音、免版权 SFX 检索与程序化声音） | 本项目随仓声音工具套件 | **MIT / CC0 可商用** |

- 7 种修辞动态补镜（`kinetic_text / data_chart / flow_diagram / proportion / day_night / chips / versus`）均由 `scripts/generate_code_broll.py`（无头 Chrome HTML + Pillow 兜底）现场原创绘制，无第三方 UI 素材版权负担。
