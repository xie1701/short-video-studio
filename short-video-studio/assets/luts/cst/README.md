# Camera CST (Color Space Transform) Standard LUTs

本目录存放用于素材规整阶段的 5 套标准相机色彩空间转换 3D `.cube` LUT（33×33×33 四面体插值精度），将常见专业 Log 与 HLG 拍摄曲线精确还原至 ITU-R BT.709 (Rec.709) 色彩空间。

## 资产列表与公开白皮书来源

| Profile | 文件名 | 传递函数与色域来源 | 18% 灰锚点 | 授权协议 |
| :--- | :--- | :--- | :---: | :---: |
| `apple_log` | `apple_log_to_rec709.cube` | Apple Log Profile (Sept 2023 White Paper) + BT.2020 | 0.4883 | CC0-1.0 |
| `slog3` | `slog3_to_rec709.cube` | Sony S-Log3 + S-Gamut3.Cine Technical Summary | 0.4106 | CC0-1.0 |
| `dlog_m` | `dlog_m_to_rec709.cube` | DJI D-Log / D-Gamut Color Space Specification (D-Log M) | 0.3988 | CC0-1.0 |
| `vlog` | `vlog_to_rec709.cube` | Panasonic VARICAM V-Log / V-Gamut Reference Manual | 0.4233 | CC0-1.0 |
| `hlg` | `hlg_to_rec709.cube` | ITU-R BT.2100-2 HLG (Inverse OETF + OOTF + BT.2020) | 0.5000 | CC0-1.0 |

## 版权与生成声明

- 全部 5 套 `.cube` 文件均由 `dev_tools/generate_camera_cst_luts.py` 依据公开技术规范数学公式与 CIE 1931 色度矩阵自研合成，采用 **CC0-1.0** 公共领域授权，不含任何第三方专有版权文件。
- 一键重新生成并执行单调性、灰阶中性及黑/中灰/白点自检：

```bash
"$HOME/.short-video-studio/venv/bin/python" dev_tools/generate_camera_cst_luts.py
```

- 仅校验已有 `.cube` 与 `manifest.json`：

```bash
"$HOME/.short-video-studio/venv/bin/python" dev_tools/generate_camera_cst_luts.py --verify-only
```
