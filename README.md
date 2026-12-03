# short-video-studio · 短视频智能制片工作室

> **不懂拍摄、不懂剪辑、不懂后期包装，也能像带着一支专业编导+后期团队一样，把一个想法或一堆手机零碎视频，变成可以直接发布、也能导进剪映继续微调的高质感短视频。**

`short-video-studio` 是一套面向 **实体门店获客** 与 **个人账号增长** 的 AI Agent Skill（技能包）。支持 **Claude Code、Antigravity（Gemini）、Cola** 等主流 AI 编程/对话工具，直接用自然语言聊天即可驱动从「选题写词 → 手机拍摄卡 → 自动选镜剪辑 → 字幕调色混音 → 质检看片 → 封面与剪映草稿交付 → 发片数据复盘」的全链路。

---

## 一、 为什么用这套工作室？（功能与核心价值）

很多做实体店或个人账号的朋友，最头疼的不是“没手机拍”，而是**不知道第一条拍什么、手机拍了一堆碎片段不会挑、交给普通 AI 一键乱剪既不合心意又改不动、还怕字体配乐侵权**。这套工作室专门解决这些问题：

| 常见痛点 | 传统手剪 / 普通 AI 一键剪辑 | `short-video-studio` 的解法 |
| :--- | :--- | :--- |
| **开局无从下手** | 要么一上来扔一堆表格，要么让人自己写脚本 | 像真人导演聊天一样，1~3 轮大白话对齐预期；没想法直接给 3 个生活化事件方向挑 1 个 |
| **盲等出片、返工崩溃** | 闷头剪完一整条，不满意只能全部推倒重来 | **视觉前置三阶梯**：先看 2×2 样图选风格 → 看图文分镜 → 看开头 6 秒 **100% 真效果微试样**，满意再出全片 |
| **口误废片多、听错店名** | 自己逐句剪气口，店名行话老被听错 | **后台静默备料**：原视频一帧不动，自动识镜、极速转写、用你的店名/术语表防听错、自动顺掉口误和重拍 |
| **画面胡乱瞎配、不居中** | 画面跟台词各演各的，字幕歪斜遮脸或被点赞栏挡住 | **先音后画 + 画面对得上台词**（零依据诚实标 0% 不瞎配）+ **以人脸为中心取景** + **540px 正中安全区** |
| **改一处就要洗全片** | 嫌音乐吵或想换个镜头，结果连字幕带节奏全变了 | **20 类一句话局部改片**：换音乐不重渲画面、改封面秒级重出、换第 X 秒镜头不动声音 |
| **导出后没法微调、怕侵权** | 只给死板 MP4，字体和 BGM 来源不明 | 同步交付 **高清 MP4 + 原生可改字剪映草稿 + HyperFrames 工程 + 双比例封面**；全仓开源可商用字体与 CC0 音频 |

---

## 二、 你属于哪一种？（5 大场景对号入座）

打开对话后，只需像平时发微信一样说一句你的情况，AI 会自动帮你归入下面 **5 条专属路线**（不把用不上的步骤塞给你），并在每一轮附上清爽的「四要素进度卡」，让你始终知道现在到哪了、只需回一个 `A / B / C` 就能往下走：

| 你的场景 | 适用人群 | 默认路线与步数 | 你最后拿到什么 |
| :--- | :--- | :--- | :--- |
| **1. 实体店从零拍** | 餐饮、美业、装修、车行等本地商家，还没拍素材 | 门店轨（默认 `style_01`）· **5 步** | 单集接地气口播稿 + 带构图示意的手机拍摄清单 + 成片、封面与可编辑草稿 |
| **2. 个人博主口播提质感** | 知识分享、职场、法律、热点点评等创作者 | 个人账号轨（默认 `style_11`）· **4 步** | 去口误精剪 + 小窗口/重点大字/金句卡质感包装 + 封面与草稿 |
| **3. 手机存货一键挑剪** | 文件夹里堆了一堆探店/干活随手拍，只想挑好的拼成片 | 自动匹配轨道 · **3 步** | 后台自动筛废片看画面 + 对齐台词剪成片 + 封面与草稿 |
| **4. 社恐不露脸 / 纯图解动画** | 不想出镜，只有产品特写，或只有一个想法/一段文字 | 不露脸实拍或零实拍物理材质引擎 · **4 步** | 全屏实物特写短片，或零实拍动态科普/产品演示动画 + 4K 双比例封面 + 分平台发布文案 |
| **5. 发片后复盘调优** | 视频发出 48 小时后，想知道为什么没爆、下一条怎么改 | 数据归因复盘 · **2 步** | 精准定位观众在哪一秒划走 + 下一条可直接照搬的改进配方 |

---

## 三、 3 分钟快速上手（小白零门槛）

### 第 1 步：一键安装

前置要求：**Python 3.10+**、**FFmpeg / FFprobe**（macOS 未安装时脚本可自动引导安装）、**Git**。

**macOS / Linux：**
```bash
git clone https://github.com/xie1701/short-video-studio.git
cd short-video-studio
bash install.sh
```

**Windows (PowerShell)：**
```powershell
git clone https://github.com/xie1701/short-video-studio.git
cd short-video-studio
.\install.ps1
```

> 安装脚本会自动：
> 1. 建立独立虚拟环境 `~/.short-video-studio/venv`（走国内高速镜像加速，不弄脏系统环境；Windows 首次运行会主动避开 C 盘存放视频工作区）；
> 2. 自动识别并部署 Skill 到本机的 **Claude Code**（`~/.claude/skills`）、**Antigravity / Gemini**（`~/.gemini/config/skills`）或 **Cola**（`~/.cola/skills`），支持 `--check-only` 只检环境和 `--skills-dir` 自定义目标目录；
> 3. 可选按需拉取本地音频增强/转写模型（详见底部「进阶 CLI 速查」）。

### 第 2 步：直接用大白话开始对话

装好后，打开你的 AI 工具，**不用记任何命令**，直接像下面这样说一句即可：

- **手里已经有拍好的素材**：
  > “帮我剪一条宣传视频，素材都在我桌面叫《周六拍的店里视频》的文件夹里（或者直接把整个文件夹拖进对话框）。口播和拍产品的片段混在一起了，你帮我挑好的剪就行。”
- **开店想拍第一条，但完全没头绪**：
  > “我开了一家现炒牛油火锅店，想拍短视频招同城客人，但完全不知道第一条拍什么、怎么拍，你带我一步步做吧。”
- **不想露脸，只有一个想法想做动画短片**：
  > “我不想出镜，想围绕‘咖啡店为什么总推中杯’做一条 45 秒的科普讲解动画，先给我挑个好看的手工纸感画风看看。”
- **视频发出去两天想复盘**：
  > “这是我发出去 48 小时后的播放、3 秒留存和咨询数据，帮我看看卡在哪了，下一条怎么改。”

> **原素材安全承诺**：你的原始视频目录**全程只读、零写入**。所有中间产物、临时文件与成品默认存放在 `~/.short-video-studio/workspaces/`（沙箱受限时自动回落至 `<素材目录>/_SVS工作区/`），绝不把杂七杂八的过程文件撒进你的素材文件夹。

### 第 3 步：本机兼容性一眼查清

一句话总结：**核心剪辑、字幕、调色、混音与导出全平台可跑；涉及 Apple Vision 的三项视觉感知（本地 OCR / 人脸自动取景 / 人像抠像）目前在 macOS 上满血，在 Windows / Linux 上会自动优雅降级（成片照出，不崩溃）。**

| 能力模块 | macOS (Apple Silicon) | macOS (Intel) | Windows x64 | Linux x64 |
| :--- | :---: | :---: | :---: | :---: |
| 剪辑 / 字幕 / 调色 / 混音 / 工程导出 | 满血支持 | 支持（较慢） | 满血支持 | 支持（需 FFmpeg ≥ 5.1） |
| 语音转写（SenseVoice 主引擎 / Whisper 兜底） | 满血支持 | 支持 | 满血支持 | 支持 |
| 本地 OCR / 人脸居中取景 / AI 人像抠像 | 满血支持 | 支持 | 优雅降级（退回居中构图 + 人工核验） | 优雅降级 |
| 零实拍物理材质渲染（需本机 Chrome + Node） | 满血支持 | 支持 | 支持 | 支持 |

想确认自己电脑能跑到哪一步、缺什么依赖，运行一行体检命令即可：
```bash
python3 short-video-studio/scripts/platform_probe.py
```

---

## 四、 运作机制：一条好视频是如何一步步诞生的？

```mermaid
flowchart LR
    A["1. 对齐预期\n三档协作 + 6锚点沟通单\n(老账号自动记住习惯)"] --> B["2. 后台静默备料\n原素材只读隔离\n看图识镜 + 转写顺稿 + 术语纠错"]
    B --> C["3. 视觉前置三阶梯\n2×2看图选风 → 分镜/三帧预审\n→ 开头6秒真效果微试样"]
    C --> D{"4. 先音后画制作\n实拍精剪 / 零实拍物理材质\n(20类一句话局部改片)"}
    D --> E["5. 把关与多端交付\n双层自动质检 + 5红线完整看片\nMP4 / 原生剪映 / HyperFrames"]
    E -.->|"发片48小时后数据复盘\n沉淀账号改进配方"| A
```

### 机制 1：像真人导演的「可控共创」节奏
- **三档协作模式**：日常对话默认 **`guided`（共创向导）**——同一阶段允许你自由多轮打磨台词或换画面，每次只抛 1~2 个带 A/B/C 默认项的轻松选择题，确认单点头前绝不盲剪；同时保留 **`balanced`（经典 3 节点）** 与 **`autopilot`（极速直出）**。
- **6 锚点沟通单与账号记忆**：开剪前分 1~3 轮自然聊清「目的 / 给谁看 / 语气 / 时长与露脸 / 主发平台 / 绝对雷区（如不要花字、别快切）」，生成大白话《创作沟通单》并可沉淀进账号长期记忆，下次开新片自动回填，免去重复盘问。
- **单集聚焦，绝不开局砸文件**：从零起号默认先给 3 个具体事件方向挑 1 个，只为这一条生成接地气口播稿和带构图示意的手机拍摄卡；需要月度排期时再按需生成 4 周内容日历。

### 机制 2：后台静默备料，绝不把脏活甩给用户
发来素材后，AI 会在后台一次性静默完成 4 件事，整理妥当后再递给你一份清爽确认单：
1. **质量盘点**：挑出清晰稳当的精华入点，识别 HDR/变帧率并统一规格。
2. **大模型多模态看图识镜**：自动抽帧拼图并用多模态看懂每段画面在拍什么，写入画面索引，**杜绝靠猜或盲选画面**。
3. **极速转写 + 术语纠偏 + 自动顺稿**：默认采用 **SenseVoice**（普通话与粤语等方言均极速准确，Whisper 兜底），自动清理口癖、重拍和现场口令；若在素材目录或项目目录放入 **`背景资料.md` / `术语表.txt` / `glossary.json`**（或在对话里提一句你的店名、品牌词、行话），系统会在识别前提示、识别后做严格同音/单字纠错并全程留痕。
4. **缺镜温和补救**：台词提到某细节但没拍到时，不抛错卡死，直接给出二选一——用程序画一张清爽图卡顶上，或手机补拍 3 秒丢进来。

### 机制 3：视觉前置「所见即所得」三阶梯
1. **阶梯 1 · 2×2 看图选风格**：绝不甩出一整张专业参数表，而是按你的赛道、露脸情况和沟通单语气，现算 3~4 款拼成高清 2×2 对比图（零实拍则生成 2×2 物理材质对比图），看图回 `A / B / C / D` 即可。
2. **阶梯 2 · 6~9 格图文故事板 / 三帧实码预审**：实拍在 2 秒内出 6~9 格分镜拼图，哪格不顺眼直接说换；零实拍先出《导演构想单》与开场/高潮/收束 **3 张真实渲染定调图**，确认质感后再开渲。
3. **阶梯 3 · 开头 6 秒 100% 真效果微试样**：快速渲染开头 6 秒，调色、阴影字幕、大字和混音与最终成片 **100% 一致**，看着顺眼再等全片渲染。

### 机制 4：「先音后画」双制作引擎 + 20 类一句话改片
先锁定纯净人声与配乐节拍骨架，再让画面切点、动态包装和拟音精确咬合声音事件，做到视听一体：

- **引擎 A · 实拍精剪引擎（内置 24 套风格）**
  - **两套样式边界**：日常默认 **`editorial`（共创模式）**——守住字族、配色、柔和投影与避脸安全区作为品牌底子，镜长/特写/花字完全顺着素材和你的雷区走；需要严格照搬样板时可显式切换 **`replica`（1:1 复刻模式）**，全维度锁死参数，改动必须经你点头豁免留痕。
  - **四项较真细节**：
    1. **真实阴影，而非粗黑描边**：经实测校验，24 套风格严格按源真值渲染半透明柔和投影（而非粗暴给白字套黑描边），字幕四端强锁 `X = 540px` 正中对称带并自动避脸。
    2. **画面真的对得上台词**：每个插画/空镜都会记录「凭什么对得上这句话」的依据（来自多模态识镜、文件名、画面 OCR 或你自己补的 `素材说明.txt`）；没有依据就诚实标 `none`，绝不胡乱硬配。
    3. **人脸为中心构图**：画中画小窗与画面推近先找人脸中位再裁剪（保留头顶余量），绝不把人头切掉一半。
    4. **片尾防断尾收口**：现成实拍常话停在半截，系统会自动诊断结尾是否收住，没收住时在片尾挂一张克制的真实行动引导卡（填实你的店名/服务，不写空泛“点赞关注”），并给出下次拍摄可补说的一句话。
- **引擎 B · 零实拍动效与物理材质引擎**
  - 内置 **6 套内置物理材质合成器**（宣纸水墨 / 孔版印刷 / 工程蓝图 / 档案看片台 / 水彩手账 / 复古荧光屏）与 **99 款美学契约**离线索引（支持本机扩展目录零拷贝 BYOL 发现）。
  - 通过 **反 PPT 六大硬检**（前 3 秒必有视觉事件、多元运镜、媒介原生转场、有效静音呼吸、零第三方落款污染、中英文阅读停留实测门禁），并由纯离线物理建模声音引擎合成四分轨音景（人声 + 稀疏拨弦乐器 + 0ms 物质拟音 + 空间底声）。实拍共创模式也可按需叠加无框透明材质卡片。
- **20 类一句话最小重算改片**
  - 看完故事板、6 秒试样或全片后，随口说「把第三句删掉」「第 12 秒晃动的镜头换掉」「不要花字」「背景音乐小声点」「换个封面」「把我的脸全换成产品特写」「换水彩手账画风」等，AI 只重跑受影响的局部环节，**锁定已确认部分绝不推倒洗全片**。

### 机制 5：双层自动质检 + 5 红线完整看片 + 复盘进化
- **双层自动门禁**：每次出片自动跑白盒契约 + 黑盒实测（`-14.0 ±1.5 LUFS` 响度、真峰值 `≤ -0.5 dBTP`、零单帧黑屏、长静音与残留重说扫描、540px 字幕居中与对比度、广告法违禁词前置拦截、片尾完整度 `ending_complete`、全商用授权清查）。
- **交付前 5 红线完整看片**：AI 必须从 `00:00` 到片尾完整观看并聆听审片预览版，核过「同场一致 / 真假口型 / 文图情绪匹配 / 画面干净无残字 / 节奏贴合主题」五条红线并落盘回执，才会交付成片与对照沟通单的《我替你做的决定》。
- **48 小时复盘闭环**：视频发出后录入真实播放、3 秒留存、完播与咨询数据，自动反查掉点秒数对应的分镜并支持对照实验，把验证有效的方法沉淀为账号专属配置。

---

## 五、 整体系统架构

```mermaid
flowchart TB
    subgraph L1["1. 交互编导与工作流层"]
        direction LR
        S1["SKILL.md 总控规范"]
        S2["6锚点沟通单 & 账号记忆\ncreative_brief.py"]
        S3["工作流守卫 & 进度卡\nworkflow_guard.py"]
        S4["对话教练 & 20类改片路由\ninteractive-coach-protocol.md"]
    end

    subgraph L2["2. 感知与静默备料层"]
        direction LR
        P1["素材只读盘点\ninventory_media.py"]
        P2["多模态看图识镜\ntag_frames.py"]
        P3["SenseVoice / Whisper 转写\n+ 术语表纠错 asr_glossary.py"]
        P4["后台文案顺稿\nscript_polish.py"]
    end

    subgraph L3["3. 先音后画制作核心 (9步流水线 + 双视觉引擎)"]
        direction LR
        M1["音频骨架锁定\nStep 1~3 · 声音/节拍事件"]
        M2["实拍精剪与包装\nStep 4~8 · 24套风格 / 人脸取景\n阴影字幕 / 真实音景 / 片尾收口"]
        M3["零实拍动效与物理材质\n6套内置物理材质合成器\n99款美学契约 + 离线物理音景"]
        M4["封面与内置子技能\nStep 9 · gbro-cover-design\naudio-tools 声音套件"]
    end

    subgraph L4["4. 质量门禁与多端导出层"]
        direction LR
        Q1["白盒/黑盒双层质检\nqa_inspector.py\nindependent_verifier.py"]
        Q2["5红线完整看片\n& 盲审取证包"]
        Q3["多端成品交付\nMP4 / 原生剪映草稿\nFCPXML / HyperFrames / OTIO"]
    end

    subgraph L5["5. 可商用资产基线 & 数据复盘层"]
        direction LR
        A1["5款开源字体 · CC0 BGM/SFX\n28套字幕模板 · 17³ LUT"]
        A2["48h 发布数据复盘 & 对照实验\ncontent_log_review.py"]
    end

    L1 --> L2 --> L3 --> L4 --> L5
    L5 -.-> L1
```

### 仓库目录地图

| 目录 / 文件 | 职责说明 |
| :--- | :--- |
| `install.sh` / `install.ps1` / `install_skill.py` | 跨平台一键环境校验与 Skill 部署脚本（自动探测本地 Agent 工具目录） |
| `short-video-studio/SKILL.md` | Agent Skill 核心总控手册（精炼高信噪比，指导 AI 协调节奏与调用脚本） |
| `short-video-studio/references/` | 17 篇结构化参考手册（小白对话协议、底层 CLI、物理材质工艺、编导方法论、数据契约、安全区、授权清单等） |
| `short-video-studio/scripts/` | 端到端制片引擎（`run_pipeline.py` 总调度、`step1`~`step9` 核心链路、备料/识镜/顺稿/质检/多端导出/复盘脚本） |
| `short-video-studio/assets/` | 全开源可商用资产库（5 款开源商用字体、24 套风格、5 大包装流派与 4 大共享剪辑规则字典、CC0 真实录制与原创配乐/音效、28 套字幕模板、6 套内置物理材质合成器与 99 款美学契约索引） |
| `short-video-studio/subskills/` | 随主技能分发的专项子技能：`gbro-cover-design`（3:4 真人出镜爆款封面，支持 Cola 自动联动）与 `audio-tools`（多轨混音、免版权 SFX 检索与程序化声音） |
| `dev_tools/` | 仓库维护、单源一致性审计（`audit_consistency.py`）与离线分发包构建工具（不随 Skill 分发包打包） |
| `tests/` | 自动化单元测试与端到端回归测试套件 |

### 内置可商用资产基线（开箱安全商用）
完整授权溯源见 [assets-attribution.md](short-video-studio/references/assets-attribution.md) 与 [THIRD_PARTY_NOTICES.md](short-video-studio/THIRD_PARTY_NOTICES.md)：
- **随仓 5 款开源可商用字体**：阿里妈妈数黑体、得意黑（SIL OFL 1.1）、思源宋体 Bold & Heavy（SIL OFL 1.1）、马善政毛笔楷书（SIL OFL 1.1）；系统私有字体（如苹方/微软雅黑）全程拦截防侵权。
- **CC0 1.0 配乐与物理音效**：实拍 24 套风格全部自带 CC0 1.0 真实录制或原创程序化 BGM 与物理材质 SFX；动画与图解叠加 15 种纯代码无版权动效拟音及离线物理建模乐器。
- **24 套实拍风格库**：**门店获客组（9 款，默认 `style_01`）** + **个人账号组（15 款，默认 `style_11`）**，含 4 款不露脸高空镜风格、28 套字幕模板与配套 `17³` 3D LUT，选用指南见 [STYLE_SPECTRUM_REPORT.md](short-video-studio/assets/style_spectrum/STYLE_SPECTRUM_REPORT.md)。

---

## 六、 导入剪映与 HyperFrames 二次编辑

成片交付时默认同时产出高清 MP4 与可编辑工程（`--exports auto` 自动尝试导出，异常时安全保留已验收 MP4）：

### 1. 导入剪映专业版（提供两条路线）
- **路线 A · 原生可改字草稿（推荐，`export_jianying_native.py`）**：
  直接生成标准 `draft_content.json` + `draft_meta_info.json` + 相对路径素材包，复制到剪映草稿目录即可打开，**字幕和花字全部为可直接在剪映里改字的真文字轨道**。
- **路线 B · FCPXML 多轨交换工程（`export_jianying.py`）**：
  打开剪映专业版 → 设置 → 全局设置 → 开启「导入工程」→ 首页点击「导入工程」，选中 `<项目>/pipeline/jianying_draft/timeline.fcpxml`：
  - 主视频轨 `V1`：精剪调色独立分镜；
  - 上层透明包装与双色字幕轨：严格保留 540px 正中对称排版与安全区避脸（可另拖入同目录 `subtitles.srt` / `*.cube` LUT 精修）；
  - 三轨解耦音频 `A1–A3`：纯净人声 `voice_master.wav`、含闪避配乐 `bgm_ducked.wav`、点睛音效 `sfx_master.wav`，可独立拉推音量。

### 2. 打开 HyperFrames 网页时间线工程
进入 `<项目>/pipeline/hyperframes_draft/`，双击 `启动HyperFrames工程.command`（macOS）或 `启动HyperFrames工程.bat`（Windows），或在目录内运行 `npx --yes hyperframes@0.9.72 preview .`。视频、字幕、花字、人声、配乐与音效均以独立时间线条目暴露，完全离线自包含。

---

## 七、 进阶指南与 CLI 命令速查（面向开发者与批量调用）

> 所有脚本内置 `maybe_reexec_in_venv()`，普通 `python3` 调用会自动切换至 `~/.short-video-studio/venv` 隔离环境。完整 50+ 开关参数与历史工程排障笔记请查阅 [cli-and-engineering-notes.md](short-video-studio/references/cli-and-engineering-notes.md)。

<details>
<summary><strong>展开查看：环境增强模型拉取、自定义术语表 / 素材说明、全链路 CLI 常用命令</strong></summary>

### 1. 可选增强模型与工具拉取
```bash
# 一键拉取 3 套轻量音频 ONNX 模型（DPDFNet2/GTCRN 人声增强 + DNSMOS P.835 质检）与 SenseVoice 转写模型
python3 short-video-studio/scripts/check_and_setup.py --download-audio-models --download-sensevoice

# 本机兼容性与降级体检
python3 short-video-studio/scripts/platform_probe.py
```

### 2. 自定义背景资料、术语表与画面说明（让转写和画面 100% 精准）
在 `<项目>/pipeline/` 或 `<原始素材目录>/` 放入以下任意文件即可自动生效：
- `背景资料.md`：自由文本，前 400 字拼入语音识别上下文提示；
- `术语表.txt`：一行一个专有名词，支持 `错词 => 正词` 硬映射（`#` 开头为注释）；
- `glossary.json`：`{"terms": ["羊排"], "replacements": {"碳火": "炭火"}}`；
- `素材说明.txt`（可选补充画面线索）：每行 `文件名 一句画面内容`（如 `IMG_4821.MOV 后厨现切鲜羊排`）。

### 3. 沟通单、单集聚焦策划与视觉前置阶梯
```bash
# 1) 保存 6 锚点创作沟通单（加 --save-account-prefs 沉淀账号长期记忆，新片用 prefill 回填）
python3 short-video-studio/scripts/creative_brief.py save \
  --pipeline-dir ./my_video/pipeline --goal store_leads --tone casual_chat \
  --duration-band 35-60s --face-mode mixed_broll --platform douyin --taboo "不要花字"

# 2) 从零策划（默认推荐 --single-episode 单集聚焦，先出 A/B/C 三个方向挑 1 条）
python3 short-video-studio/scripts/run_pipeline.py \
  --account demo --entry new --track store --industry catering --offer "现炒牛油火锅" \
  --interaction-mode guided --creative-brief ./my_video/pipeline/00_creative_brief.json --single-episode

# 3) 看图选风格：生成 2×2 高清视觉对比卡（无实拍改用 --opuscar-menu-card）
python3 short-video-studio/scripts/apply_style_spectrum.py \
  --menu store --menu-card ./my_video/pipeline/00_style_menu_card.jpg \
  --brief ./my_video/pipeline/00_creative_brief.json

# 4) 阶梯 1 → 阶梯 2 → 阶梯 3 → 全片出片
python3 short-video-studio/scripts/run_pipeline.py --account demo --raw-dir ./raw_media --track store --interaction-mode guided --mode plan-only
python3 short-video-studio/scripts/run_pipeline.py --account demo --raw-dir ./raw_media --track store --mode storyboard
python3 short-video-studio/scripts/run_pipeline.py --account demo --raw-dir ./raw_media --track store --mode hook-sample --hook-sample-sec 6.0
python3 short-video-studio/scripts/run_pipeline.py --account demo --raw-dir ./raw_media --track store --mode full --style-id style_01 --creative-mode editorial
```

### 4. 局部改片、复刻锁与零实拍物理材质动画
```bash
# 仅改画面（锁定音轨一比特不变） / 改词重锁音轨
python3 short-video-studio/scripts/run_pipeline.py --account demo --raw-dir ./raw_media --track store --mode reedit-visuals --prefer-broll-only
python3 short-video-studio/scripts/run_pipeline.py --account demo --raw-dir ./raw_media --track creator --mode relock-voice --script-json ./new_script.json

# 显式 1:1 复刻模式与单项豁免留痕（日常创作默认使用 editorial 共创模式）
python3 short-video-studio/scripts/run_pipeline.py --account demo --raw-dir ./raw_media --track store --mode full --style-id style_01 --creative-mode replica
python3 short-video-studio/scripts/style_lock.py --pipeline-dir ./my_video/pipeline --waive subtitles.font_size --reason "用户同意放大字号"

# 零实拍知识讲解动画（先加 --style-frames-only 出构想单与三帧实码预审，确认后去掉开关出全片）
python3 short-video-studio/scripts/run_pipeline.py \
  --account demo --track creator --mode knowledge-animation \
  --anim-title "注意力的价格" --anim-idea "每天解锁96次手机却只记得3次" \
  --anim-ratio 9x16 --visual-engine opuscar --opuscar-style ink-wash --style-frames-only
```

### 5. 独立导出、质检、复盘与维护工具
```bash
# 独立导出原生剪映草稿 / FCPXML / HyperFrames
python3 short-video-studio/scripts/export_jianying_native.py --pipeline-dir ./my_video/pipeline
python3 short-video-studio/scripts/export_jianying.py --pipeline-dir ./my_video/pipeline
python3 short-video-studio/scripts/export_hyperframes.py --pipeline-dir ./my_video/pipeline

# 双层质检与画面↔台词语义对位审计
python3 short-video-studio/scripts/qa_inspector.py --pipeline-dir ./my_video/pipeline
python3 dev_tools/audit_broll_semantics.py --pipeline-dir ./my_video/pipeline

# 发片 48 小时后录入数据复盘
python3 short-video-studio/scripts/content_log_review.py \
  --account demo --track store \
  --add-json '{"track":"store","platform":"douyin","video_id":"v-01","title":"新店开门","published_at":"2026-11-08T10:00:00+08:00","captured_at":"2026-11-10T10:00:00+08:00","observation_hours":48,"duration_sec":42,"traffic_source":"local_feed","metrics":{"retention_3s":{"numerator":8500,"denominator":18500},"completion_rate":{"numerator":5180,"denominator":18500},"inquiry_rate":{"numerator":37,"denominator":18500}}}'

# 仓库一致性审计 & 构建 macOS / Windows 离线分发 ZIP 包
python3 dev_tools/audit_consistency.py
python3 dev_tools/build_release_zips.py --targets macos-arm64 win-x64 --whisper-model small
```

</details>

---

## 八、 核心文档导航

| 想了解什么 | 查阅文档 |
| :--- | :--- |
| **Agent 核心工作流总控手册** | [short-video-studio/SKILL.md](short-video-studio/SKILL.md) |
| **小白对话协议、破冰话术与 20 类一句改片路由** | [interactive-coach-protocol.md](short-video-studio/references/interactive-coach-protocol.md) |
| **完整 CLI 参数表、工程机制与历史排障笔记** | [cli-and-engineering-notes.md](short-video-studio/references/cli-and-engineering-notes.md) |
| **零实拍物理材质导演工艺与三帧预审手册** | [opuscar-director-craft.md](short-video-studio/references/opuscar-director-craft.md) |
| **流水线中间文件数据契约（Step 1~9 / 导出 / 复盘）** | [pipeline-schemas.md](short-video-studio/references/pipeline-schemas.md) |
| **24 套风格直观选用指南** | [STYLE_SPECTRUM_REPORT.md](short-video-studio/assets/style_spectrum/STYLE_SPECTRUM_REPORT.md) |
| **选题与文案方法论速查 / 完整总库** | [methodology-cheatsheet.md](short-video-studio/references/methodology-cheatsheet.md) · [建立可循环的内容系统.md](<short-video-studio/references/建立可循环的内容系统.md>) |
| **竖屏安全区与可商用资产授权清单** | [platform-safe-zones.md](short-video-studio/references/platform-safe-zones.md) · [assets-attribution.md](short-video-studio/references/assets-attribution.md) |
