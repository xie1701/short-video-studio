# audio-tools（随 `short-video-studio` 分发的声音子技能套件）

本目录打包 `short-video-studio` 配套的三项声音工程子技能，随主技能独立分发：

- `audio-mixing/`：基于 FFmpeg 的多轨混音、EQ、动态压缩、侧链闪避与两遍响度校准规范。
- `sfx-sources/`：免费可商用物理拟音 / UI 音效检索与并发下载工具（Pixabay / Freesound / Mixkit / Kenney）。
- `procedural-audio/`：离线程序化配乐与动效拟音合成套件（纯 Python + 可选 Surge XT / sfizz 适配器）。

## 短视频交付统一响度与真峰硬门禁（与主仓口径完全一致）

- **集成响度（Integrated Loudness）**：`-14.0 LUFS`（允许容差 `±1.5 LUFS`）。
- **最终真峰值（True Peak）**：成片解码流严格 `≤ -0.5 dBTP`。
- **AAC 真峰回抬防护**：48 kHz WAV 经 AAC MDCT 编码通常会抬升 `+1.0 ~ +1.2 dBTP`；最终母带 WAV 导出须预留至少 `1.2 dB` 余量（推荐控制 WAV 真峰 `≤ -1.7 dBTP`），并在封装为 MP4/AAC 后以 `ebur128=peak=true` 复测解码流。
- **播客 / 广播参考说明**：原 `-16 LUFS / ≤ -1.0 dBTP` 仅作长音频播客（Podcast）或传统广播（Broadcast）可选参考，不适用于短视频平台成片交付。
