#!/usr/bin/env python3
"""Wave 1 (W1.2) 真色彩管理管线单元测试：
1. 标准 Camera CST 3D .cube LUT 数学生成器与资产清单校验（Apple Log / S-Log3 / D-Log M / V-Log / HLG -> Rec.709）
2. Step 1 规整链路：彻底移除旧伪 Log eq 调参、精准路由 Camera CST lut3d、10-bit 中间管线与 8/10-bit 封装、HDR bt2390 降级安全
3. Step 7 真色彩管理：纯 NumPy CIE Lab ΔE2000、editorial 模式 3200K↔6000K 强力跨镜白平衡对齐（ΔE2000 < 6.0）、
   123° 局部肤色高斯软遮罩二级保护（锁肤色不偏青/不蜡黄/不发暗且保留非肤色背景饱和度与对比度、保满额 LUT 强度不发灰）、
   非 macOS 经 vision_backend 正常采样动态人脸
"""

from __future__ import annotations

import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "short-video-studio" / "scripts"
DEV_TOOLS_DIR = REPO_ROOT / "dev_tools"
for _p in (str(SCRIPTS_DIR), str(DEV_TOOLS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import common as C
import generate_camera_cst_luts as CST_GEN
import step1_normalize as S1
import step7_color_grade as S7
import vision_backend as VB


def _write_cyan_push_cube_lut(path: Path, size: int = 9) -> Path:
    """构造一个 9^3 偏青压暗测试风格 LUT，用于验证 123° 局部肤色保护烘焙。"""
    grid = np.linspace(0.0, 1.0, size, dtype=np.float32)
    bb, gg, rr = np.meshgrid(grid, grid, grid, indexing="ij")
    ident = np.stack([rr, gg, bb], axis=-1).reshape(-1, 3)
    graded = np.stack([
        np.clip(ident[:, 0] * 0.62, 0.0, 1.0),
        np.clip(ident[:, 1] * 0.94, 0.0, 1.0),
        np.clip(ident[:, 2] * 1.18 + 0.05, 0.0, 1.0),
    ], axis=-1)
    C.write_cube_lut(path, graded, size, "Test_CyanPush_Style")
    return path


class TestCameraCstLutGenerator(unittest.TestCase):
    def test_cst_manifest_and_readme_contract(self) -> None:
        cst_dir = REPO_ROOT / "short-video-studio" / "assets" / "luts" / "cst"
        manifest_path = cst_dir / "manifest.json"
        readme_path = cst_dir / "README.md"
        self.assertTrue(manifest_path.is_file(), "缺少 assets/luts/cst/manifest.json")
        self.assertTrue(readme_path.is_file(), "缺少 assets/luts/cst/README.md")

        doc = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(doc.get("license"), "CC0-1.0")
        self.assertIn("CC0-1.0", str(doc.get("license_declaration") or ""))
        self.assertIn("gray_diagonal_monotonic", doc.get("validation_criteria") or {})

        profiles = doc.get("profiles") or {}
        expected = {
            "apple_log": "apple_log_to_rec709.cube",
            "slog3": "slog3_to_rec709.cube",
            "dlog_m": "dlog_m_to_rec709.cube",
            "vlog": "vlog_to_rec709.cube",
            "hlg": "hlg_to_rec709.cube",
        }
        self.assertEqual(set(profiles.keys()), set(expected.keys()))
        for key, fname in expected.items():
            entry = profiles[key]
            self.assertEqual(entry.get("filename"), fname)
            self.assertEqual(entry.get("license"), "CC0-1.0")
            self.assertTrue(entry.get("reference_spec"))
            self.assertTrue(entry.get("input_transfer"))

    def test_generate_and_validate_all_five_cube_luts_size9(self) -> None:
        with tempfile.TemporaryDirectory(prefix="svs_test_cst_") as td:
            out_dir = Path(td)
            rep = CST_GEN.generate_all_cst_luts(out_dir=out_dir, size=9, write_manifest=True)
            self.assertTrue(rep["ok"], f"CST LUT 生成自检失败: {rep}")
            self.assertEqual(len(rep["profiles"]), 5)

            for key, cfg in CST_GEN.CST_PROFILES.items():
                cube_path = out_dir / cfg["filename"]
                self.assertTrue(cube_path.is_file(), f"未写出 {cube_path.name}")
                arr, sz, title = CST_GEN.parse_cube_file(cube_path)
                self.assertEqual(sz, 9)
                self.assertEqual(arr.shape, (9 ** 3, 3))
                self.assertEqual(title, cfg["title"])

                chk = CST_GEN.validate_cst_lut_array(key, arr, sz)
                self.assertTrue(chk["ok"], f"{key} 数学校验未通过: {chk}")
                self.assertGreaterEqual(chk["min_gray_step"], -1e-5)
                self.assertLessEqual(chk["max_neutral_chroma_err"], 1e-4)
                self.assertLessEqual(chk["black_out"], 0.02)
                self.assertGreaterEqual(chk["white_out"], 0.98)
                self.assertGreaterEqual(chk["middle_gray_out"], 0.35)
                self.assertLessEqual(chk["middle_gray_out"], 0.52)

            ver = CST_GEN.verify_cst_dir(out_dir)
            self.assertTrue(ver["ok"], f"verify_cst_dir 失败: {ver}")

            # 验证 ensure_cst_lut 在已有文件时直读复用，缺失时按需自动生成
            slog_path = out_dir / "slog3_to_rec709.cube"
            mtime_before = slog_path.stat().st_mtime_ns
            reused = CST_GEN.ensure_cst_lut("slog3", cst_dir=out_dir, size=9)
            self.assertEqual(reused, slog_path)
            self.assertEqual(reused.stat().st_mtime_ns, mtime_before)

            slog_path.unlink()
            regenerated = CST_GEN.ensure_cst_lut("slog3", cst_dir=out_dir, size=9)
            self.assertTrue(regenerated.is_file())
            arr2, sz2, _ = CST_GEN.parse_cube_file(regenerated)
            self.assertEqual(sz2, 9)
            self.assertTrue(CST_GEN.validate_cst_lut_array("slog3", arr2, sz2)["ok"])

    def test_canonicalize_cst_profile_aliases(self) -> None:
        self.assertEqual(CST_GEN.canonicalize_cst_profile("AppleLog"), "apple_log")
        self.assertEqual(CST_GEN.canonicalize_cst_profile("s-log3"), "slog3")
        self.assertEqual(CST_GEN.canonicalize_cst_profile("D-Log M"), "dlog_m")
        self.assertEqual(CST_GEN.canonicalize_cst_profile("dlog"), "dlog_m")
        self.assertEqual(CST_GEN.canonicalize_cst_profile("v-log"), "vlog")
        self.assertEqual(CST_GEN.canonicalize_cst_profile("arib-std-b67"), "hlg")
        with self.assertRaises(ValueError):
            CST_GEN.canonicalize_cst_profile("unknown_xyz_curve")


class TestStep1NormalizeColorPipeline(unittest.TestCase):
    def test_legacy_fake_log_eq_completely_removed(self) -> None:
        src_text = (SCRIPTS_DIR / "step1_normalize.py").read_text(encoding="utf-8")
        self.assertNotIn("contrast=1.18:saturation=1.22:gamma=0.92", src_text)
        self.assertNotIn("contrast=1.18", src_text)
        self.assertNotIn("gamma=0.92", src_text)

    def test_detect_camera_log_profile_routing(self) -> None:
        # 带 bt2020 的 Apple Log 必须优先识别为 apple_log 而非普通 PQ HDR
        meta_apple = {
            "format": {"tags": {"com.apple.quicktime.camera.log": "Apple Log"}},
            "streams": [{"codec_type": "video", "color_primaries": "bt2020", "color_transfer": "bt2020-10"}],
        }
        self.assertEqual(S1.detect_camera_log_profile(meta_apple, src=Path("clip_apple_log.mov")), "apple_log")

        meta_slog3 = {
            "format": {"tags": {"comment": "Sony S-Log3 S-Gamut3.Cine"}},
            "streams": [{"codec_type": "video"}],
        }
        self.assertEqual(S1.detect_camera_log_profile(meta_slog3, src=Path("A001.MP4")), "slog3")

        meta_dlogm = {
            "format": {"tags": {}},
            "streams": [{"codec_type": "video"}],
        }
        self.assertEqual(S1.detect_camera_log_profile(meta_dlogm, src=Path("DJI_0012_DLogM.MP4")), "dlog_m")
        self.assertEqual(S1.detect_camera_log_profile(meta_dlogm, src=Path("PANA_VLog_01.MOV")), "vlog")

        meta_hlg = {
            "format": {"tags": {}},
            "streams": [{"codec_type": "video", "color_transfer": "arib-std-b67", "color_primaries": "bt2020"}],
        }
        self.assertEqual(S1.detect_camera_log_profile(meta_hlg, src=Path("iphone_hdr.mov")), "hlg")

        meta_pq = {
            "format": {"tags": {}},
            "streams": [{"codec_type": "video", "color_transfer": "smpte2084", "color_primaries": "bt2020"}],
        }
        self.assertIsNone(S1.detect_camera_log_profile(meta_pq, src=Path("pq_clip.mov")))

        # 显式 shot_meta["log_profile"] = "vlog" 仍保持精准路由
        self.assertEqual(
            S1.detect_camera_log_profile(meta_dlogm, src=Path("clip_01.mp4"), shot_meta={"log_profile": "vlog"}),
            "vlog",
        )
        # 显式 v-log / v_log / Panasonic + 独立词 log 仍正常识别
        self.assertEqual(S1.detect_camera_log_profile(meta_dlogm, src=Path("GH6_v-log_01.mov")), "vlog")
        self.assertEqual(S1.detect_camera_log_profile(meta_dlogm, src=Path("GH6_v_log_02.mov")), "vlog")
        meta_pana_log = {
            "format": {"tags": {"make": "Panasonic", "comment": "Log Profile"}},
            "streams": [{"codec_type": "video"}],
        }
        self.assertEqual(S1.detect_camera_log_profile(meta_pana_log, src=Path("clip_01.mov")), "vlog")

    def test_detect_camera_log_profile_no_false_positives_on_rec709(self) -> None:
        """普通 Rec.709 日常视频（含 iPhone Apple make 与日常文件名 vlog/dialog/slogan/unclog/analog）绝不可误判为 Log。"""
        plain_rec709 = {
            "format": {"tags": {}},
            "streams": [{
                "codec_type": "video",
                "color_primaries": "bt709",
                "color_transfer": "bt709",
                "color_space": "bt709",
            }],
        }
        for fname in (
            "daily_vlog.mp4",
            "探店vlog_01.mov",
            "MyVlog_2026.mp4",
            "DAILY_VLOG_01.MP4",
            "unclog_demo.mp4",
            "slogan_intro.mov",
            "flogging_test.mp4",
            "analog_film.mp4",
            "dialog_01.mov",
            "catalog_product.mp4",
        ):
            self.assertIsNone(
                S1.detect_camera_log_profile(plain_rec709, src=Path(fname)),
                f"普通 Rec.709 文件 {fname!r} 不应误判为 Log",
            )

        # iPhone 普通 Rec.709（带 com.apple.quicktime.make: Apple）搭配 vlog/dialog/blog/catalog 文件名及标签绝不可误判为 apple_log
        iphone_rec709 = {
            "format": {"tags": {"com.apple.quicktime.make": "Apple", "com.apple.quicktime.model": "iPhone 16 Pro"}},
            "streams": [{
                "codec_type": "video",
                "color_primaries": "bt709",
                "color_transfer": "bt709",
                "color_space": "bt709",
            }],
        }
        for fname in ("daily_vlog.mov", "dialog_01.mov", "blog_rec709.mov", "catalog_shot.mov"):
            self.assertIsNone(
                S1.detect_camera_log_profile(iphone_rec709, src=Path(fname)),
                f"iPhone 普通 Rec.709 {fname!r} 不应误判为 apple_log",
            )

        # 即便 format.tags 同时出现 Apple make 与包含 vlog/dialog 的标题，且传入 common.detect_vfr_hdr 结果，也不得误判
        iphone_with_title = {
            "format": {"tags": {"com.apple.quicktime.make": "Apple", "title": "daily_vlog dialog"}},
            "streams": [{
                "codec_type": "video",
                "color_primaries": "bt709",
                "color_transfer": "bt709",
                "color_space": "bt709",
            }],
        }
        vh_iphone = C.detect_vfr_hdr(iphone_with_title)
        self.assertIsNone(
            S1.detect_camera_log_profile(iphone_with_title, vh=vh_iphone, src=Path("daily_vlog.mov")),
            "iPhone 普通 Rec.709 带 daily_vlog title 不应被误判为 apple_log",
        )

        # Panasonic 普通 Rec.709 文件名为 daily_vlog.mp4 亦不可误判为 V-Log
        pana_rec709 = {
            "format": {"tags": {"make": "Panasonic"}},
            "streams": [{"codec_type": "video", "color_primaries": "bt709", "color_transfer": "bt709"}],
        }
        self.assertIsNone(S1.detect_camera_log_profile(pana_rec709, src=Path("daily_vlog.mp4")))

    def test_build_normalize_vf_chain_cst_lut_hdr_and_10bit_intermediate(self) -> None:
        crop_tx = {"scaled_w": 1920, "scaled_h": 1080, "crop_x": 420, "crop_y": 0}
        with tempfile.TemporaryDirectory(prefix="svs_test_step1_cst_") as td:
            cst_dir = Path(td)
            CST_GEN.generate_cst_lut("apple_log", out_dir=cst_dir, size=9)
            CST_GEN.generate_cst_lut("slog3", out_dir=cst_dir, size=9)

            with mock.patch.object(S1, "ffmpeg_has_filter", return_value=True):
                # 1. Apple Log -> 32-bit 浮点进 lut3d(tetrahedral) -> 10-bit 中间管线 -> 8-bit 封装
                plan8 = S1.build_normalize_vf_chain(
                    crop_tx, was_hdr=True, log_profile="apple_log", bit_depth=8, cst_dir=cst_dir
                )
                vf8 = plan8["vf_chain"]
                self.assertIn("format=gbrpf32le,lut3d=file='", vf8)
                self.assertIn("apple_log_to_rec709.cube", vf8)
                self.assertIn(":interp=tetrahedral", vf8)
                self.assertIn("format=yuv420p10le", vf8)
                self.assertIn("format=yuv420p,", vf8)
                self.assertEqual(plan8["cst_lut_applied"], "apple_log_to_rec709.cube")
                self.assertEqual(plan8["cst_method"], "camera_cst_lut3d")
                self.assertEqual(plan8["intermediate_bit_depth"], 10)
                self.assertEqual(plan8["output_bit_depth"], 8)

                # 2. --bit-depth 10 直通 yuv420p10le
                plan10 = S1.build_normalize_vf_chain(
                    crop_tx, was_hdr=False, log_profile="slog3", bit_depth=10, cst_dir=cst_dir
                )
                self.assertIn("slog3_to_rec709.cube", plan10["vf_chain"])
                self.assertTrue(
                    "format=yuv420p10le,setparams=" in plan10["vf_chain"],
                    f"10-bit 末步封装缺失: {plan10['vf_chain']}",
                )
                self.assertEqual(plan10["output_bit_depth"], 10)
                self.assertIn("yuv420p10le", S1._bt709_encode_args(10))
                self.assertIn("yuv420p", S1._bt709_encode_args(8))

                # 3. PQ HDR -> zscale + tonemap=bt2390 + 10-bit 中间管线
                plan_hdr = S1.build_normalize_vf_chain(
                    crop_tx, was_hdr=True, log_profile=None, bit_depth=8, cst_dir=cst_dir, prefer_bt2390=True
                )
                self.assertIn("zscale=t=linear:npl=100", plan_hdr["vf_chain"])
                self.assertIn("tonemap=tonemap=bt2390:desat=0", plan_hdr["vf_chain"])
                self.assertIn("format=yuv420p10le", plan_hdr["vf_chain"])
                self.assertTrue(plan_hdr["hdr_tonemapped"])

                # 4. 缺失 .cube 时优雅降级为安全曲线，不崩溃、不含拍脑袋 eq
                empty_dir = cst_dir / "empty"
                empty_dir.mkdir()
                plan_fb = S1.build_normalize_vf_chain(
                    crop_tx, was_hdr=False, log_profile="vlog", bit_depth=8, cst_dir=empty_dir
                )
                self.assertEqual(plan_fb["cst_method"], "log_curve_fallback")
                self.assertIsNone(plan_fb["cst_lut_applied"])
                self.assertIn("curves=all=", plan_fb["vf_chain"])
                self.assertNotIn("eq=contrast=1.18", plan_fb["vf_chain"])

    def test_normalize_single_media_manifest_fields_and_bt2390_fallback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="svs_test_step1_norm_") as td:
            root = Path(td)
            src_hdr = root / "pq_hdr_clip.mov"
            src_hdr.write_bytes(b"fake_hdr_media")
            out_dir = root / "01_normalized"
            out_dir.mkdir()

            fake_hdr_probe = {
                "format": {"duration": "3.0"},
                "streams": [{
                    "codec_type": "video",
                    "width": 1920,
                    "height": 1080,
                    "r_frame_rate": "30/1",
                    "avg_frame_rate": "30/1",
                    "color_transfer": "smpte2084",
                    "color_primaries": "bt2020",
                    "color_space": "bt2020nc",
                }],
            }
            fake_out_probe = {
                "format": {"duration": "3.0"},
                "streams": [{
                    "codec_type": "video",
                    "width": 1080,
                    "height": 1920,
                    "r_frame_rate": "30/1",
                    "avg_frame_rate": "30/1",
                }],
            }

            calls: list[str] = []

            def fake_run_cmd(cmd, check=False, **kwargs):
                vf_idx = cmd.index("-vf") + 1
                vf_str = cmd[vf_idx]
                calls.append(vf_str)
                if "tonemap=tonemap=bt2390" in vf_str:
                    return types.SimpleNamespace(returncode=1, stdout="", stderr="bt2390 not supported in vf_tonemap")
                Path(cmd[-1]).write_bytes(b"normalized_mp4_bytes")
                return types.SimpleNamespace(returncode=0, stdout="", stderr="")

            def fake_ffprobe(p: Path):
                return fake_hdr_probe if p == src_hdr else fake_out_probe

            shot_meta = {"faces": [{"bbox": {"x": 0.35, "y": 0.20, "w": 0.25, "h": 0.35}}]}
            with mock.patch.object(S1, "find_bin", return_value="/usr/bin/ffmpeg"), \
                 mock.patch.object(S1, "ffmpeg_has_filter", return_value=True), \
                 mock.patch.object(S1, "ffprobe_media", side_effect=fake_ffprobe), \
                 mock.patch.object(S1, "run_cmd", side_effect=fake_run_cmd):
                item = S1.normalize_single_media(
                    src_hdr, out_dir, idx=1, role_hint="a_roll", shot_meta=shot_meta, bit_depth=8
                )

            self.assertEqual(len(calls), 2, "首次 bt2390 失败后应自动降级至 hable 重试成功")
            self.assertIn("tonemap=tonemap=bt2390", calls[0])
            self.assertIn("tonemap=tonemap=hable", calls[1])
            self.assertTrue(item["hdr_tonemapped"])
            self.assertEqual(item["cst_method"], "hdr_zscale_hable_fallback")
            self.assertIsNone(item["cst_lut_applied"])
            self.assertEqual(item["intermediate_bit_depth"], 10)
            self.assertEqual(item["output_bit_depth"], 8)


class TestStep7ColorScienceAndSkinProtection(unittest.TestCase):
    def test_cie_delta_e2000_sharma_reference_and_rgb_api(self) -> None:
        # Sharma, Wu & Dalal (2005) Table 1 Pair 1 国际标准检验值 = 2.0425
        de_ref = S7.compute_lab_delta_e2000((50.0, 2.6772, -79.7751), (50.0, 0.0, -82.7485))
        self.assertAlmostEqual(de_ref, 2.0425, places=3)

        # RGB API：相同色为 0，黑白约 100，0..1 与 0..255 自动等价，支持批量图像数组
        self.assertAlmostEqual(S7.compute_cie_delta_e2000((128, 128, 128), (128, 128, 128)), 0.0, places=5)
        self.assertAlmostEqual(S7.compute_cie_delta_e2000((0, 0, 0), (255, 255, 255)), 100.0, places=2)
        de_f = S7.compute_cie_delta_e2000((0.8, 0.5, 0.3), (0.4, 0.5, 0.7))
        de_u = S7.compute_cie_delta_e2000((204, 128, 77), (102, 128, 179))
        self.assertAlmostEqual(de_f, de_u, delta=0.35)

        img1 = np.full((8, 8, 3), [200, 150, 120], dtype=np.uint8)
        img2 = np.full((8, 8, 3), [120, 150, 200], dtype=np.uint8)
        per_px = S7.compute_cie_delta_e2000(img1, img2, per_pixel=True)
        self.assertEqual(per_px.shape, (8, 8))
        self.assertAlmostEqual(float(np.mean(per_px)), S7.compute_cie_delta_e2000(img1, img2), places=5)

    def test_editorial_3200k_6000k_wb_alignment_reduces_delta_e_below_6(self) -> None:
        hero_6000k = {"yavg": 132.0, "uavg": 140.0, "vavg": 121.0, "ylow": 60.0, "yhigh": 198.0, "ystd": 53.8}
        warm_3200k = {"yavg": 130.0, "uavg": 105.0, "vavg": 149.0, "ylow": 58.0, "yhigh": 196.0, "ystd": 53.8}

        corr_ed = S7.compute_hero_and_shot_correction(
            warm_3200k, hero_6000k, is_hero=False, skin_ycbcr=None, style_id=None, creative_mode="editorial"
        )
        self.assertGreater(corr_ed["delta_e2000_before"], 18.0)
        self.assertLess(corr_ed["delta_e2000_after"], 6.0, f"3200K->6000K 拉齐后 ΔE2000 应 < 6.0: {corr_ed}")
        self.assertGreater(abs(corr_ed["rm"]), 0.018, "editorial 模式应放宽旧 ±0.018 色温钳位")
        self.assertLessEqual(abs(corr_ed["rm"]), 0.08)
        self.assertGreater(abs(corr_ed["bm"]), 0.018)
        self.assertLessEqual(abs(corr_ed["bm"]), 0.08)
        self.assertGreater(corr_ed["wb_gains"][2], 1.20, "3200K 暖镜应有效拉升蓝通道增益")
        self.assertLess(corr_ed["wb_gains"][0], 0.90, "3200K 暖镜应柔和压低红通道增益")

        with mock.patch.object(S7, "ffmpeg_has_filter", return_value=True):
            vf_ed = S7._build_vf_for_corr(corr_ed, lut_path=None, lut_strength=0.0, style_color={})
        self.assertTrue(vf_ed.startswith("eq="), f"滤镜链须保持 eq= 开头以兼容既有契约: {vf_ed}")
        self.assertIn("colorchannelmixer=", vf_ed)
        self.assertIn("colorbalance=", vf_ed)

        # 反向跳色：Hero 3200K 暖镜 vs 6000K 冷镜同样需拉齐至 ΔE2000 < 6.0
        corr_rev = S7.compute_hero_and_shot_correction(
            hero_6000k, warm_3200k, is_hero=False, skin_ycbcr=None, style_id=None, creative_mode="editorial"
        )
        self.assertGreater(corr_rev["delta_e2000_before"], 18.0)
        self.assertLess(corr_rev["delta_e2000_after"], 6.0, f"6000K->3200K 拉齐后 ΔE2000 应 < 6.0: {corr_rev}")

        # 高光已贴边镜头（yhigh=232）防过曝软限幅：不得过度提亮或过曝推红
        bright_cool = {"yavg": 180.0, "uavg": 138.0, "vavg": 122.0, "ylow": 100.0, "yhigh": 232.0, "ystd": 51.5}
        corr_hl = S7.compute_hero_and_shot_correction(
            bright_cool, warm_3200k, is_hero=False, skin_ycbcr=None, style_id=None, creative_mode="editorial"
        )
        self.assertLessEqual(corr_hl["brightness"], 0.08)
        self.assertLessEqual(max(corr_hl["wb_gains"]), 1.65)

        # replica 模式严守既有保守上限，零破坏老单测
        corr_rep = S7.compute_hero_and_shot_correction(
            warm_3200k, hero_6000k, is_hero=False, skin_ycbcr=None, style_id=None, creative_mode="replica"
        )
        self.assertLessEqual(abs(corr_rep["rm"]), 0.018)
        self.assertLessEqual(abs(corr_rep["bm"]), 0.018)
        self.assertLessEqual(abs(corr_rep["brightness"]), 0.028)
        self.assertEqual(corr_rep["wb_gains"], [1.0, 1.0, 1.0])

    def test_local_skin_gaussian_protection_locks_skin_without_hurting_background(self) -> None:
        # 构造 64x64 合成帧：左上 123° 健康肤色，其余三象限为蓝天/绿植/深青背景
        frame = np.zeros((64, 64, 3), dtype=np.uint8)
        frame[:32, :32] = (204, 158, 128)   # 健康肤色 (Cb≈110, Cr≈149, Y≈158)
        frame[:32, 32:] = (36, 138, 232)    # 鲜亮蓝天
        frame[32:, :32] = (42, 178, 66)     # 翠绿植物
        frame[32:, 32:] = (20, 145, 165)    # 青蓝背景

        # 施加激进偏青+压暗风格（导致肤色偏青出扇区且明显变暗，同时背景高对比/饱和）
        graded_f = frame.astype(np.float32) / 255.0
        graded_f[..., 0] = np.clip(graded_f[..., 0] * 0.60, 0.0, 1.0)
        graded_f[..., 1] = np.clip(graded_f[..., 1] * 0.92, 0.0, 1.0)
        graded_f[..., 2] = np.clip(graded_f[..., 2] * 1.15 + 0.04, 0.0, 1.0)
        graded = np.clip(np.rint(graded_f * 255.0), 0, 255).astype(np.uint8)

        # 验证未保护前肤色已明显偏青越界且变暗
        ys0, cbs0, crs0 = S7._rgb_01_to_ycbcr(frame[:32, :32].astype(np.float64) / 255.0)
        yg0, cbg0, crg0 = S7._rgb_01_to_ycbcr(graded[:32, :32].astype(np.float64) / 255.0)
        self.assertTrue(C.SKIN_YCBCR_RANGE["cb_min"] <= float(cbs0.mean()) <= C.SKIN_YCBCR_RANGE["cb_max"])
        self.assertTrue(C.SKIN_YCBCR_RANGE["cr_min"] <= float(crs0.mean()) <= C.SKIN_YCBCR_RANGE["cr_max"])
        self.assertLess(float(crg0.mean()), C.SKIN_YCBCR_RANGE["cr_min"], "测试调色应把肤色推偏青越界")
        self.assertLess(float(yg0.mean()), float(ys0.mean()) - 15.0, "测试调色应把肤色明显压暗")

        # 施加 123° 局部肤色高斯软遮罩二级保护
        protected, diag = S7.apply_local_skin_secondary_protection(
            frame, graded, protection_strength=0.85, luma_protect=0.75, return_diagnostics=True
        )
        self.assertEqual(protected.dtype, np.uint8)
        self.assertEqual(protected.shape, frame.shape)

        # 1) 肤色区成功锁回健康扇区且托起亮度防发暗
        yp, cbp, crp = S7._rgb_01_to_ycbcr(protected[:32, :32].astype(np.float64) / 255.0)
        self.assertTrue(
            C.SKIN_YCBCR_RANGE["cb_min"] <= float(cbp.mean()) <= C.SKIN_YCBCR_RANGE["cb_max"],
            f"保护后肤色 Cb 越界: {float(cbp.mean()):.1f}",
        )
        self.assertTrue(
            C.SKIN_YCBCR_RANGE["cr_min"] <= float(crp.mean()) <= C.SKIN_YCBCR_RANGE["cr_max"],
            f"保护后肤色 Cr 越界: {float(crp.mean()):.1f}",
        )
        self.assertGreater(float(yp.mean()), float(yg0.mean()) + 10.0, "局部保护应阻止肤色发暗")

        # 2) 非肤色背景（蓝天、绿植、青背景）严格无损保留原有饱和度与对比度
        for name, sl in (("blue_sky", (slice(0, 32), slice(32, 64))),
                         ("green_leaf", (slice(32, 64), slice(0, 32))),
                         ("cyan_bg", (slice(32, 64), slice(32, 64)))):
            max_diff = int(np.max(np.abs(protected[sl].astype(np.int16) - graded[sl].astype(np.int16))))
            self.assertLessEqual(max_diff, 1, f"非肤色区 {name} 不应被肤色保护拉灰或失真，max_diff={max_diff}")
        self.assertLess(diag["max_non_skin_delta"], 0.005)

    def test_build_skin_protected_cube_lut_and_run_step7_preserves_full_strength(self) -> None:
        with tempfile.TemporaryDirectory(prefix="svs_test_step7_skin_lut_") as td:
            pdir = Path(td)
            src_lut = _write_cyan_push_cube_lut(pdir / "cyan_push.cube", size=9)
            out_lut = pdir / "protected_preview.cube"
            lut_p, eff, meta = S7.build_skin_protected_cube_lut(src_lut, 0.75, out_lut, skin_protection=0.85)
            self.assertEqual(lut_p, out_lut)
            self.assertAlmostEqual(eff, 0.75, places=3)
            self.assertTrue(meta["enabled"])
            self.assertGreater(meta["max_skin_shift_saved"], 0.05)
            self.assertLess(meta["max_non_skin_delta"], 0.005)

            # 端到端 mock run_step7：验证触发肤色偏离时优先启用局部肤色 LUT 烘焙，保住满额 0.72 强度而非压到 0.45
            hero_mp4 = pdir / "hero_6000k.mp4"
            warm_mp4 = pdir / "warm_3200k.mp4"
            hero_mp4.write_bytes(b"fake_hero")
            warm_mp4.write_bytes(b"fake_warm")

            C.write_json(pdir / "style_spectrum_applied.json", {
                "style_id": "style_21",
                "creative_mode": "editorial",
            })
            C.write_json(pdir / "01_manifest.json", {
                "items": [
                    {
                        "normalized_mp4": str(hero_mp4),
                        "role": "a_roll",
                        "faces": [{"bbox": {"x": 0.25, "y": 0.15, "w": 0.40, "h": 0.45}}],
                    },
                    {
                        "normalized_mp4": str(warm_mp4),
                        "role": "b_roll",
                        "faces": [],
                    },
                ]
            })
            C.write_json(pdir / "04_edl.json", {
                "style_id": "style_21",
                "clips": [
                    {
                        "clip_id": "clip_001",
                        "track_role": "a_roll",
                        "media_path": str(hero_mp4),
                        "source_in_sec": 0.0,
                        "duration_sec": 3.0,
                        "timeline_in_sec": 0.0,
                    },
                    {
                        "clip_id": "clip_002",
                        "track_role": "b_roll",
                        "media_path": str(warm_mp4),
                        "source_in_sec": 0.0,
                        "duration_sec": 3.0,
                        "timeline_in_sec": 3.0,
                    },
                ],
            })

            hero_st = {"yavg": 132.0, "uavg": 140.0, "vavg": 121.0, "ylow": 60.0, "yhigh": 198.0, "ystd": 53.8}
            warm_st = {"yavg": 130.0, "uavg": 105.0, "vavg": 149.0, "ylow": 58.0, "yhigh": 196.0, "ystd": 53.8}

            def fake_stats(mp: Path, s_in: float = 0.0, dur: float = 3.0):
                return dict(hero_st if mp == hero_mp4 else warm_st)

            def fake_skin(mp: Path, fb: dict, at_sec: float = 0.2, extra_vf=None):
                if extra_vf is None or extra_vf == "null":
                    return {"skin_y": 152.0, "skin_cb": 110.0, "skin_cr": 150.0, "mask_ratio": 0.82}
                blended_p = pdir / "07_blended_lut.cube"
                head = blended_p.read_text(encoding="utf-8", errors="ignore")[:240] if blended_p.is_file() else ""
                if "SkinProtected_" in head:
                    return {"skin_y": 148.0, "skin_cb": 113.0, "skin_cr": 148.0, "mask_ratio": 0.82}
                # 无局部保护时模拟偏青出扇区
                return {"skin_y": 118.0, "skin_cb": 138.0, "skin_cr": 122.0, "mask_ratio": 0.82}

            with mock.patch.object(S7, "resolve_lut_path", return_value=src_lut), \
                 mock.patch.object(S7, "probe_clip_color_stats", side_effect=fake_stats), \
                 mock.patch.object(S7, "probe_face_skin_ycbcr", side_effect=fake_skin), \
                 mock.patch.object(S7, "_detect_clip_dynamic_faces", return_value={}), \
                 mock.patch.object(S7, "ffmpeg_has_filter", return_value=True):
                plan = S7.run_step7(pdir, track="store", style_id="style_21", lut_strength=0.72)

            self.assertEqual(plan["creative_mode"], "editorial")
            self.assertAlmostEqual(plan["lut_strength"], 0.72, places=2, msg="应通过局部肤色保护保住满额 0.72 LUT 强度")
            self.assertTrue(plan["skin_secondary_protection"]["enabled"])
            self.assertTrue(plan["skin_secondary_protection"]["preserved_full_lut_strength"])
            self.assertGreater(plan["cross_shot_color_match"]["mean_delta_e2000_before"], 18.0)
            self.assertLess(plan["cross_shot_color_match"]["mean_delta_e2000_after"], 6.0)
            self.assertTrue(plan["cross_shot_color_match"]["delta_e2000_improved"])
            # 确认磁盘落盘的 LUT 确实是带局部肤色保护的版本
            disk_lut_head = (pdir / "07_blended_lut.cube").read_text(encoding="utf-8")[:240]
            self.assertIn("SkinProtected_", disk_lut_head)
            # 既有必填字段完整保留
            for req_key in ("step", "style_id", "lut_name", "lut_strength", "lut_path", "hero_stats", "color_effects", "clip_plans"):
                self.assertIn(req_key, plan)

    def test_non_macos_dynamic_faces_via_vision_backend(self) -> None:
        with tempfile.TemporaryDirectory(prefix="svs_test_step7_vb_") as td:
            aroll_mp4 = Path(td) / "aroll_linux.mp4"
            aroll_mp4.write_bytes(b"fake_aroll_video")
            clips = [{
                "clip_id": "clip_aroll_01",
                "track_role": "a_roll",
                "media_path": str(aroll_mp4),
                "source_in_sec": 0.0,
                "duration_sec": 2.4,
            }]
            manifest_by_mp4 = {str(aroll_mp4): {"normalized_mp4": str(aroll_mp4), "role": "a_roll"}}

            def fake_subproc_run(cmd, **kwargs):
                Path(cmd[-1]).write_bytes(b"\xff\xd8\xff\xe0FAKEJPG\xff\xd9")
                return types.SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

            def fake_vb_detect_faces(images, *, backend=None):
                return {
                    "ok": True,
                    "status": "ok",
                    "backend": "opencv_yunet",
                    "diagnostic": "mocked linux yunet backend",
                    "frames": [
                        {
                            "source": str(p),
                            "width": 540,
                            "height": 960,
                            "faces": [{"bbox": {"x": 0.24, "y": 0.16, "w": 0.36, "h": 0.42}, "confidence": 0.96}],
                            "backend": "opencv_yunet",
                            "status": "ok",
                        }
                        for p in images
                    ],
                    "faces": [],
                }

            with mock.patch("platform.system", return_value="Linux"), \
                 mock.patch.object(S7, "find_bin", return_value="/usr/bin/ffmpeg"), \
                 mock.patch.object(S7.subprocess, "run", side_effect=fake_subproc_run), \
                 mock.patch.object(VB, "detect_faces", side_effect=fake_vb_detect_faces):
                dyn = S7._detect_clip_dynamic_faces(clips, manifest_by_mp4)

            self.assertIn("clip_aroll_01", dyn, "非 macOS 环境下应通过 vision_backend 成功采样动态人脸")
            self.assertGreaterEqual(len(dyn["clip_aroll_01"]), 3)
            at_sec, bbox = dyn["clip_aroll_01"][0]
            self.assertIsInstance(at_sec, float)
            self.assertAlmostEqual(bbox["x"], 0.24, places=3)
            self.assertAlmostEqual(bbox["w"], 0.36, places=3)


if __name__ == "__main__":
    unittest.main()
