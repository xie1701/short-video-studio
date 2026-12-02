# 跨行业公开基准测试素材集与对抗性毒丸套件

本目录仅保存轻量级元数据清单与构建说明，**绝不将任何 `.mp4` / `.mov` / `.wav` / `.webm` 大体积二进制提交入 Git**。所有实际下载与合成的基准媒体统一落盘于仓库根目录的 `test_output/benchmark_corpus/`（已由 `.gitignore` 的 `test_output/` 规则忽略）。

## 一、快速构建与验收命令

在仓库根目录执行（默认自动探测直连优先以规避本机 socks 代理 TLS 异常，建议配合 `env -u` 显式清理代理环境变量）：

```bash
# 1) 一键下载 6 行业公开真实素材 + 确定性合成 6 类对抗性毒丸 + ffprobe/解码全量校验
env -u http_proxy -u https_proxy -u all_proxy -u ftp_proxy \
  "$HOME/.short-video-studio/venv/bin/python" dev_tools/build_benchmark_corpus.py \
  --download --synthesize-adversarial --verify --validate-manifest

# 2) 分步运行（按需）
env -u http_proxy -u https_proxy -u all_proxy -u ftp_proxy \
  "$HOME/.short-video-studio/venv/bin/python" dev_tools/build_benchmark_corpus.py --download --industries catering,talking_head

"$HOME/.short-video-studio/venv/bin/python" dev_tools/build_benchmark_corpus.py --synthesize-adversarial
"$HOME/.short-video-studio/venv/bin/python" dev_tools/build_benchmark_corpus.py --verify
"$HOME/.short-video-studio/venv/bin/python" dev_tools/build_benchmark_corpus.py --validate-manifest
```

### 落盘目录结构

```text
test_output/benchmark_corpus/          # 全部 gitignored，可随时重新构建
├── _cache/                            # 原始公开视频下载缓存（断点复用）
├── raw/                               # 6 行业标准化公开实拍短片（5–20s，H.264/AAC BT.709）
│   ├── catering/
│   ├── workshop/
│   ├── home_space/
│   ├── clinic_beauty/
│   ├── talking_head/
│   └── code_demo/
└── adversarial/                       # 6 类对抗性烂素材毒丸套件（每类自带 ground-truth JSON）
    ├── poison_reverb_noise/
    ├── poison_log_mixed_wb/
    ├── poison_retake_interruption/
    ├── poison_opaque_filenames/
    ├── poison_talking_broll/
    └── poison_handheld_shake/
```

## 二、6 行业公开真实素材清单（100% 开源/公版可商用）

所有远端源均来自免登录、无 CAPTCHA、无反爬限制的 **Wikimedia Commons 官方 MediaWiki API**，脚本在下载前会强制执行开源协议白名单校验（自动拦截 `NC` / `ND` / `Fair Use` / 未知协议）。详细 URL、作者、裁剪区间及下载后的实测 `sha256` / `ffprobe` 参数见 `dev_tools/benchmark_corpus/sources.json`。

| 行业分类 | Clip ID | 公开来源文件（Wikimedia Commons / 本仓） | 作者 | 许可协议 | 测试定位 |
|---|---|---|---|---|---|
| `catering` | `catering_01_espresso_bar` | `File:Sunday Morning Espresso Routine - Grind + distribute + tamp + extraction (15-Second Abridged Version).webm` | Scott Schiller | CC BY 2.0 | 饮品吧台近景操作、细节光影与动作切点 |
| `catering` | `catering_02_wok_kitchen` | `File:Cuisine au wok au Sun Sep (Beynost).webm` | Benoît Prieur | CC0 1.0 | 餐饮后厨炒锅烹饪动作与蒸汽特写 |
| `workshop` | `workshop_01_wood_bandsaw` | `File:Scheppach Basato 5-4 band saw.webm` | Work With Sounds (Pekko Vuorela / Aleksi Klemetti) | CC BY 3.0 | 木工工坊带锯实操与机械现场噪声 |
| `workshop` | `workshop_02_auto_mechanic` | `File:Auto mechanic.webm` | daSupremo | CC BY-SA 4.0 | 汽修工坊实操近景（兜底含铁匠锻造实拍） |
| `home_space` | `home_space_01_interior_walkthrough` | `File:Mayan Theatre, Los Angeles (Historic Theatre Photography).webm` | Mike Hume | CC BY-SA 4.0 | 建筑室内大空间漫游与复杂混合光源 |
| `home_space` | `home_space_02_showroom_hall` | `File:Himalayan Tibet Museum - Darjeeling - Ground Floor (6).webm` | Sumitsurai | CC BY-SA 4.0 | 室内展厅/展陈空间运镜 |
| `clinic_beauty` | `clinic_beauty_01_lab_clinic` | `File:Stock lab footage.webm` | U.S. CDC | Public Domain (`PD-USGov-HHS-CDC`) | 洁净临床/护肤实验室操作镜头 |
| `clinic_beauty` | `clinic_beauty_02_health_pro` | `File:I Am CDC - Rebecca Guerin.webm` | U.S. CDC / HHS | Public Domain (`PD-USGov-HHS-CDC`) | 健康/临床专业人像出镜与自然肤色基准 |
| `talking_head` | `talking_head_01_yue_speaker` | `File:WIKITONGUES- Joseph speaking Siyi Yue.webm` | Wikitongues & Joseph Ho | CC BY-SA 4.0 | 真人正面粤语口播（人脸肤色、唇动与 SenseVoice 压测） |
| `talking_head` | `talking_head_02_en_speaker` | `File:WIKITONGUES- William speaking English.webm` | Daniel Bogre Udell (Wikitongues) | CC BY-SA 4.0 | 真人正面英语口播（兼作毒丸双人插话与张嘴 B-roll 源） |
| `code_demo` | `code_demo_01_python_screencast` | `File:Handling Files in Python Using the with Keyword.webm` | Adam Gaweda | CC BY 3.0 | 真实 Python 编程录屏与代码可读性 |
| `code_demo` | `code_demo_02_deterministic_chart` | 本仓确定性 PIL + FFmpeg 渲染脚本（无 PIL 回落 Wikimedia 编程录屏） | short-video-studio | CC0 1.0 | 9:16 竖屏代码 + 动态柱状图 OCR 与版面安全区压测 |

## 三、6 类对抗性烂素材毒丸基准（`--synthesize-adversarial`）

所有毒丸均基于真实下载素材通过固定随机种子与确定性 FFmpeg 滤镜链合成（完整兼容本机 FFmpeg 9.0.2：零 `drawtext`、零 `-vsync`、零逐帧动态 `scale`），并输出机读 Ground-Truth 清单用于 Wave 1–3 自动化回归评分：

| 毒丸套件 | 核心退化与陷阱构造 | Ground-Truth 清单 | 压测目标（Wave 1–3） |
|---|---|---|---|
| `poison_reverb_noise` | 纯 stdlib 生成确定性物理房间脉冲响应（`room_ir_rt60_085s.wav`，RT60≈0.85s 早反射+空气吸收衰减尾）经 FFmpeg `afir` FFT 卷积 + 非平稳油烟机低频轰鸣（55–380Hz 慢调制）与街道起伏噪声 | `case_manifest.json` | 音频去混响/降噪、人声清晰度与 ASR 抗噪鲁棒性 |
| `poison_log_mixed_wb` | 模拟低对比度平坦 Log 曲线（`curves` + 低饱和）+ 3200K 严重偏暖 + 6000K+ 严重偏冷镜头，并拼接 12s 相邻色温跳变序列 | `case_manifest.json`（含精确切点与色温真值） | Log 还原、肤色向量守护与跨镜白平衡一致性 |
| `poison_retake_interruption` | 拼接「Take 1 口误中断 → 0.72s 句内长卡顿 → 远场带通混响场外插话 → Take 2 完整重说」单条 A-roll | `case_manifest.json`（含 4 段精确秒级起止与 `drop/trim/keep` 真值） | 重说去重、0.7s+ 句内卡顿裁切与场外插话剔除 |
| `poison_opaque_filenames` | 将 6 行业素材全部改名为无语义相机号（`IMG_4021.MOV` / `DJI_0814.MP4` 等）且 `-map_metadata -1` 剥离全部标签 | `ground_truth_mapping.json`（置于 `raw_pool/` 外部防作弊） | 纯视觉内容标引与角色识别（禁用文件名启发式） |
| `poison_talking_broll` | B-roll 池故意混入正面张嘴说话镜头：**带原声版 (`clip_b03.mp4`) + 静音版 (`clip_b04.mp4`, `-an`)** | `case_manifest.json`（含 `is_talking_face` 与 `muted_trap` 真值） | 画外音叠张嘴人脸穿帮拦截（击穿纯音频检测漏洞） |
| `poison_handheld_shake` | 叠加多频正弦手持平移微抖与微滚转，并混排 16:9 横屏、9:16 竖屏与二阶段 `-display_rotation:v:0 90` 注入 Display Matrix 的伪横屏素材 | `case_manifest.json`（含 coded/display 几何真值） | 旋转矩阵解析、横竖混排智能构图与稳像处理 |

## 四、合规与校验守则

1. **零大文件入库**：`git status` 与 `git diff --cached` 严禁出现 `test_output/` 或任何 `.mp4`/`.mov`/`.wav`/`.webm` 文件。
2. **零隐私路径**：所有清单中的路径均为仓库相对 POSIX 路径，可用 `--validate-manifest` 自动扫描校验。
3. **FFmpeg 9.0.2 适配**：全脚本禁用 `-vsync`（统一 `-fps_mode cfr`）、禁用 `drawtext`（代码图表演示走 PIL 逐帧管道）、禁用逐帧动态 `scale`（手持抖动采用恒定预放大 + `rotate` + 时变 `crop`）。
