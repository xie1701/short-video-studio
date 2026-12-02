# 物理材质导演工艺、三帧实码预审与多端导出手册

本文档系统规范无实拍动效短片（`--mode knowledge-animation` / `--mode code-video`）与实拍无框叠层卡片（`--card-renderer opuscar`）的新一代物理材质导演工作流，涵盖**导演构想单、反 PPT 六大硬检、三帧实码预审、6 套内置物理材质合成器与 99 款美学契约 BYOL 路由、无框透明卡片隔离红线、离线物理建模乐器与物质拟音、多端可编辑工程导出及 Tier 2 按需扩展入口**。

> **路径与口径约定**：文中 `scripts/...`、`assets/...`、`references/...` 均相对于 `short-video-studio/` 根目录。实拍剪辑模板仍为 **24 套风格**（`style_01` ~ `style_24`）；本文所述物理材质体系独立提供 **6 套内置物理材质合成器** 与 **99 款美学契约**离线索引，二者各司其职、互不冲突。面向用户沟通时请严格使用大白话，绝不向用户输出底层技术词或第三方落款。

---

## 一、 导演构想单（8 要素）与反 PPT 六大硬检

零实拍动效或代码制片启用 `--visual-engine opuscar` 后，开渲前必须先产出结构化 `00_treatment.json` 与 100% 大白话人读版 `00_导演构想单.md`（由 `scripts/director_treatment.py` 生成并通过 `validate_plain_cn` 审计）：

1. **8 要素导演构想单（`00_treatment.json`）**：
   - `title` / `topic` / `logline`：一句话核心命题与视觉材质绑定；
   - `candidate_structures`：给出 3 套差异化候选讲法（反常识破题 / 正反日常对照 / 脉络拐点推进）并说明取舍理由；
   - `three_acts`：三段起承转合（开场定调 / 中段转折 / 结尾落印）；
   - `shots`：逐幕景别（`wide` / `close_up` / `medium` / `macro` / `overhead`）、机位动词（`push_in` / `pan_right` / `pull_out` / `drift_orbit` / `snap_focus` / `glide_up`）、运镜理由、媒介原生转场与 6 类视觉原型（`hero_metaphor` / `kinetic_diagram` / `comparison_split` / `timeline_scroll` / `data_reveal` / `seal_payoff`）；
   - `beat_sheet`：逐秒视觉与节奏落点表（前 3 秒必有核心视觉事件）；
   - `sound_plan`：三层声效计划（空间底声 + 稀疏物理配乐 + 动作拟音），并显式规划 `j_cuts`（声音提前约 0.18 秒入画）与 `silence_drops`（反转或收束前的真实安静留白）；
   - `subtitle_style`：原生融合字幕与安全区约束；
   - `style_frame_times`：3 个代表时间点（开场定调 / 招牌高潮 / 核心收束），直供三帧实码预审。
2. **反 PPT 六大硬检门禁（`scripts/director_treatment.py audit`）**：
   - `opening_3s_event`：前 3 秒必须出现明确主视觉与节奏事件；
   - `camera_move_diversity`：机位动词不少于 3 种（短于 10 秒允许不少于 2 种），严禁静止幻灯片；
   - `signature_and_native_transition`：必须含至少 1 处招牌高潮镜头，全片必须使用媒介原生转场（严禁纯淡入淡出/透明度溶切或机械硬切）；
   - `silence_drop_breathing`：全片至少 1 处有效静音留白（`silence_drops`），拒绝配乐从头满铺到尾；
   - `zero_brand_pollution`：零第三方品牌或模型落款污染；
   - `readcheck_gate`：联动 `scripts/capture_html_video.mjs` 的 `--readcheck` 阅读时长硬门禁（中文按 `4.5 字/秒 + 1.5 秒`、英文按 `15 字母/秒 + 1.5 秒` 实测文字停留与边界，不通过直接阻断）。

```bash
# 生成 8 要素 00_treatment.json 与大白话 00_导演构想单.md
python3 scripts/director_treatment.py build --topic "咖啡定价背后的商业逻辑" --style ink-wash --out-dir <项目>/pipeline

# 执行 6 项反 PPT 硬检（可附 --readcheck-json 联动实测报告）
python3 scripts/director_treatment.py audit --treatment <项目>/pipeline/00_treatment.json
```

---

## 二、 视觉前置阶梯融合：2×2 物理材质盲选与三帧实码预审

让新手在等待全片渲染前就能**10 秒看图选材质、几秒看定调三联图拍板**：

1. **2×2 物理材质视觉对比卡（`scripts/apply_style_spectrum.py --opuscar-menu-card`）**：
   - 结合话题与 `00_creative_brief.json` 语气调用 `scripts/opuscar_bridge.py` 选出 4 款差异化材质（兼顾浅纸手工感与深底精密/微光感）；
   - 优先使用本地无头 Chrome 真实渲染 4 格代表画面并拼成 `1080×1440` 高清 2×2 对比卡（无浏览器环境自动优雅降级为高质量 Pillow 质感样卡）；
   - 标注 `A / B / C / D`、大白话名称、特点标签、适用内容与声音氛围，用户直接回一个字母即可定下。
2. **三帧实码预审（`--style-frames-only`）**：
   - 在 `--mode knowledge-animation` 或 `--mode code-video` 加 `--visual-engine opuscar --style-frames-only`，先落盘 `00_treatment.json`、`00_导演构想单.md` 与真实渲染的 3×1 横排定调图 `00_style_frames_3up.png`（① 开场定调 / ② 招牌高潮 / ③ 核心收束）并**立即返回退出**，绝不盲跑耗时全片渲染；
   - 用户确认三帧质感、构图与大白话构想单顺眼后，去掉 `--style-frames-only` 即可直出完整成片与可编辑工程。

```bash
# 1) 生成 2×2 物理材质对比卡供用户看图回 A/B/C/D
python3 scripts/apply_style_spectrum.py --opuscar-menu-card <项目>/pipeline/00_opuscar_menu_card.jpg --topic "咖啡定价背后的商业逻辑" --brief <项目>/pipeline/00_creative_brief.json

# 2) 无实拍先跑三帧实码预审（产出构想单 + 00_style_frames_3up.png 后立即退出）
python3 scripts/run_pipeline.py --account <账号> --track creator --mode knowledge-animation --anim-title "咖啡定价逻辑" --anim-idea "中间选项其实是利润锚点" --anim-ratio 9x16 --visual-engine opuscar --opuscar-style ink-wash --style-frames-only
```

---

## 三、 6 套内置物理材质合成器与 99 款美学契约 BYOL 路由

所有材质运行时脚本与着色器均离线随仓打包在 `assets/opuscar_runtime/`（含 `camera_rig.js`、`cadence.js`、`stage_contract.js` 及 `compositors/`）：

| 物理材质合成器 ID | 大白话名称 | 旗舰 Slug | 画面节律与底色 | 原生转场 | 物理乐器与拟音家族 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `ink_wash_paper` | 宣纸水墨 | `ink-wash` | 12fps 手工拍二 · 暖纸底 | `ink_bleed`（湿墨晕开） | 古琴/琵琶 + 落墨/扫纸/木印 |
| `risograph_print` | 孔版印刷 | `risograph` | 12fps 手工拍二 · 暖纸底 | `roller_sweep`（滚筒扫墨） | 木吉他/拇指琴 + 滚筒/走纸 |
| `blueprint_draft` | 工程蓝图 | `blueprint` | 30fps 电影顺滑 · 深蓝底 | `blueprint_scan`（蓝图光带） | 八音盒/拨弦低音 + 铅笔/直尺 |
| `archive_lighttable` | 档案看片台 | `archive-lighttable` | 30fps 电影顺滑 · 暖白底 | `slide_push`（幻灯片平推） | 低音提琴/竖琴 + 灯箱开关/滑轨 |
| `watercolor_journal` | 水彩手账 | `watercolor` | 12fps 手工拍二 · 水彩纸底 | `page_fold`（厚纸轻翻） | 尼龙吉他/竖琴 + 蘸水/湿刷/折纸 |
| `crt_phosphor` | 复古荧光屏 | `ascii-crt` | 30fps 电影顺滑 · 暗夜底 | `crt_warp`（扫描信号切） | 拨弦/拇指琴 + 显像管/磁带仓 |

- **99 款美学契约离线索引与零拷贝 BYOL 动态发现**：
  - `assets/opuscar_catalog/styles_index.json` 离线保存全部 **99 款美学契约**元数据，无外部依赖即可平滑映射到仓内 **6 套内置物理材质合成器**；
  - `scripts/opuscar_bridge.py` 在运行期动态探测本机外部风格目录（`$LEMO_OPUSCAR_HOME`，默认 `~/lemo-opuscar`）及用户自建风格目录（`$LEMO_MY_STYLES_DIR`，默认 `~/lemo-my-styles`），仅返回本地文件路径指针，绝不拷贝或内嵌上游文档；
  - 可随时通过 `scripts/apply_style_spectrum.py --opuscar-search "<关键词>"` 或 `scripts/opuscar_bridge.py --search "<关键词>"` 检索全部 99 款美学契约与本地自建风格。

---

## 四、 实拍无框物理材质透明叠层卡片与隔离红线

在实拍流水线（`--mode full` / `--mode hook-sample` / `--mode reedit-visuals`）中，可按需启用 `--card-renderer opuscar`（可搭配 `--opuscar-style <slug>`）将动效信息卡片升级为无黑底大盒的**无框物理材质透明 `.mov` 叠层**（`assets/motion_templates/opuscar_cards.html` + `scripts/motion_html_renderer.py`），并自动按卡片 `.events.json` 挂接 **0ms 物质拟音**（`scripts/step6_packaging.py`）：

- **严格激活条件**：仅在 `--creative-mode editorial`（日常共创模式）且当前风格**不是** `style_01` / `style_02` / `style_03` / `style_17` 时生效；
- **黄金风格与复刻模式绝对零侵扰红线**：
  - `--creative-mode replica`（1:1 像素复刻模式）**强制忽略** `--card-renderer opuscar`，确保源草稿样式一像素不漂移；
  - `style_01` / `style_02` / `style_03` / `style_17` 四套黄金实拍风格在主流程中受保护跳过自动无框卡片覆写，守护既有门店与口播基准零回归。

---

## 五、 离线物理建模乐器、0ms 物质拟音与真峰安全母带

物理声音引擎（`scripts/physical_audio_engine.py` + `scripts/opuscar_audio/pluck.py` + `scripts/opuscar_audio/sfx.py`）100% 纯离线 NumPy 物理波形建模（零外部版权采样依赖，检测到 `numba` 自动加速、未装自动走纯 NumPy 零报错）：

- **事件驱动四分轨架构**：消费 `capture_html_video.mjs` 导出的 `events.json`，自动合成并分离落盘 4 条 48kHz 立体声分轨——`08_voice_stem.wav`（人声）、`08_music_stem.wav`（稀疏物理拨弦乐器，有人声时自动闪避）、`08_sfx_stem.wav`（0ms 精确对齐物质拟音与 0.18s J-cut 提前入画）、`08_ambience_stem.wav`（轻柔空间底声，反转前按 `silence_drops` 真实压至 `-60dB` 静音留白）；
- **真峰安全母带**：自动迭代校准至 `-14.0 ±1.5 LUFS`、真峰值 `≤ -0.5 dBTP`，单次 AAC 编码后 `-c:a copy` 无损合流 BT.709 视频，杜绝二次编码失真。

---

## 六、 多端可编辑工程导出

1. **知识讲解动画双端可编辑工程（`scripts/knowledge_animator.py`）**：
   - 启用 `--visual-engine opuscar` 渲染完成后自动调用 `export_knowledge_animation_editables()`，同步导出：
     - **HyperFrames 可编辑工程**（`hyperframes_draft/`：离线 HTML 时间轴 + 主画面 + 原生可改字幕轨 + 四分轨音频 + 随仓字体）；
     - **剪映原生可编辑草稿**（`jianying_native/`：`draft_content.json` + `draft_meta_info.json` + 相对路径媒体 + 真文字字幕轨 + 独立四分轨音频）。
2. **实拍与代码制片三端保真承载**：
   - `scripts/export_hyperframes.py`、`scripts/export_jianying_native.py`、`scripts/export_otio.py` 均完整保留无框物理材质透明 `.mov` 卡片资产索引与 0ms 物质拟音轨，导入剪映、HyperFrames Studio 或达芬奇（OTIO）后仍可独立调整。

---

## 七、 Tier 2 按需扩展入口（不装也能 100% 跑通）

默认离线环境即可零报错使用全部 6 套 2D/WebGL2 物理材质与物理建模乐器；若需进一步解锁 3D 立体风格或真实乐器采样库，按需执行一键扩展：

```bash
# 查看离线索引、BYOL 外部库与 Tier 2 扩展就绪状态
python3 scripts/opuscar_bridge.py --status
python3 scripts/physical_audio_engine.py --status

# 可选 Tier 2：按需安装 Three.js（3D 扩展）与真实乐器采样支持（soundfile / soxr）
python3 scripts/check_and_setup.py --install-3d --install-sampler
```
