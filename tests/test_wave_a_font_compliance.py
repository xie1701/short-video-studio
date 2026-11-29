"""Wave A2 回归测试：商用授权收严、asr_sensevoice 原声合规、私有字体清理、OFL LICENSE 齐全、粤语全字形开源兜底、28 套字幕模板一致。"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "short-video-studio" / "scripts"))

from common import maybe_reexec_in_venv  # noqa: E402

maybe_reexec_in_venv()

from PIL import Image, ImageDraw  # noqa: E402

import compliance_guard as CG  # noqa: E402
import glyph_fallback as GF  # noqa: E402
from common import ASSETS_DIR, load_subtitle_templates, read_json, write_json  # noqa: E402


def _render_probe_bytes(font, ch: str) -> bytes:
    img = Image.new("L", (160, 160), 0)
    ImageDraw.Draw(img).text((20, 20), ch, font=font, fill=255)
    return img.tobytes()


class WaveAFontAndComplianceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def test_asr_sensevoice_treated_as_real_voice_no_rewrite(self):
        segs = [
            {"id": "s1", "text": "第一次来门店最怕踩坑", "start_sec": 0.0, "end_sec": 2.0},
            {"id": "s2", "text": "我们家味道绝对是全网第一好吃", "start_sec": 2.0, "end_sec": 4.5},
            {"id": "s3", "text": "每天现切食材看得到", "start_sec": 4.5, "end_sec": 7.0},
        ]
        rep = CG.audit_script_compliance(segs, source_type="asr_sensevoice", pipeline_dir=self.root, auto_action=True)
        self.assertTrue(rep["is_real_voice"])
        self.assertEqual(rep["auto_rewritten_count"], 0)
        self.assertEqual(rep["dropped_real_voice_ids"], ["s2"])
        self.assertFalse(segs[0].get("is_filler"))
        self.assertTrue(segs[1].get("is_filler"))
        self.assertEqual(segs[1].get("drop_reason"), "compliance_must_violation")
        self.assertEqual(segs[1]["text"], "我们家味道绝对是全网第一好吃")

    def test_local_private_self_use_tightened_commercial_blocked(self):
        loc_dir = self.root / "loc_assets"
        priv_bgm = loc_dir / "sound_vibe" / "bgm" / "private_demo.mp3"
        priv_bgm.parent.mkdir(parents=True)
        priv_bgm.write_bytes(b"private-audio")

        pdir = self.root / "pipe_private"
        pdir.mkdir()
        font_p = ASSETS_DIR / "fonts" / "SourceHanSerifCN-Heavy.otf"
        write_json(pdir / "03_audio_events.json", {"bgm": {"file": str(priv_bgm)}})
        write_json(pdir / "05_subtitles.json", {"font_path": str(font_p), "entries": []})

        orig_env = os.environ.get("SVS_LOCAL_ASSETS_DIR")
        os.environ["SVS_LOCAL_ASSETS_DIR"] = str(loc_dir)
        try:
            manifest = CG.build_asset_license_manifest(pdir)
            self.assertFalse(manifest["passed"])
            self.assertFalse(manifest["all_commercial_verified"])
            self.assertTrue(manifest["self_use_only"])
            self.assertEqual(manifest["local_private_self_use_count"], 1)
            self.assertEqual(manifest["unregistered_count"], 1)

            bgm_ent = next(e for e in manifest["assets"] if e["kind"] == "bgm")
            self.assertEqual(bgm_ent["source_tier"], "local_private_self_use")
            self.assertFalse(bgm_ent["commercial_ok"])
            self.assertFalse(bgm_ent["commercial_verified"])
            self.assertTrue(bgm_ent["self_use_ok"])
            self.assertIn("仅限本机自用", bgm_ent["license"])
            self.assertIn("不可直接对外商用", bgm_ent["license"])
            self.assertTrue(any("仅限本机自用" in w and "不可直接对外商用" in w for w in manifest["warnings"]))
        finally:
            if orig_env is None:
                os.environ.pop("SVS_LOCAL_ASSETS_DIR", None)
            else:
                os.environ["SVS_LOCAL_ASSETS_DIR"] = orig_env

    def test_builtin_only_manifest_passes_and_all_verified(self):
        pdir = self.root / "pipe_clean"
        pdir.mkdir()
        font_p = ASSETS_DIR / "fonts" / "SmileySans-Oblique.ttf"
        sfx_p = ASSETS_DIR / "sound_vibe" / "sfx" / "style_01_ui.wav"
        self.assertTrue(sfx_p.is_file())
        write_json(pdir / "05_subtitles.json", {"font_path": str(font_p), "entries": []})
        write_json(pdir / "06_packaging.json", {"sfx_cues": [{"file": str(sfx_p)}], "visual_elements": []})
        manifest = CG.build_asset_license_manifest(pdir)
        self.assertTrue(manifest["passed"])
        self.assertTrue(manifest["all_commercial_verified"])
        self.assertFalse(manifest["self_use_only"])
        self.assertEqual(manifest["local_private_self_use_count"], 0)

    def test_font_aliases_and_glyph_fallback_zero_proprietary_fonts(self):
        aliases_p = ASSETS_DIR / "fonts" / "font_aliases.json"
        raw_txt = aliases_p.read_text(encoding="utf-8")
        self.assertNotIn("STHeiti", raw_txt)
        self.assertNotIn("PingFang", raw_txt)
        self.assertNotIn("assets/fonts/jianying", raw_txt)

        doc = read_json(aliases_p)
        entries = doc.get("entries") or {}
        self.assertTrue(entries)
        for name, item in entries.items():
            self.assertNotEqual(item.get("kind"), "missing", f"残留 missing 商业字体条目: {name}")
            self.assertNotEqual(item.get("kind"), "bundled", f"残留剪映 bundled 商业字体条目: {name}")
            rel = item.get("file") or ""
            target = (ASSETS_DIR.parent / rel).resolve()
            self.assertTrue(target.is_file(), f"alias {name} 指向不存在的文件: {rel}")

        chain = GF.glyph_fallback_chain(strict=True)
        self.assertTrue(chain)
        fonts_root = (ASSETS_DIR / "fonts").resolve()
        for ref in chain:
            self.assertIn(fonts_root, Path(ref.path).resolve().parents)
            self.assertNotIn("STHeiti", ref.filename)
        self.assertTrue((fonts_root / "fallback" / "PlangothicP1-Regular.ttf").is_file())
        for priv_name in ("STHeiti Medium.ttc", "STHeiti Light.ttc", "/System/Library/Fonts/STHeiti Medium.ttc", "PingFang.ttc"):
            self.assertIsNone(GF.resolve_font_ref(priv_name))

    def test_all_28_subtitle_templates_consistent_and_no_otf_typo(self):
        raw_tpl_txt = (ASSETS_DIR / "subtitle_templates" / "templates.json").read_text(encoding="utf-8")
        self.assertNotIn("SmileySans-Oblique.otf", raw_tpl_txt)

        tpls = load_subtitle_templates()
        self.assertEqual(len(tpls), 28)
        ass_map = read_json(ASSETS_DIR / "fonts" / "font_aliases.json")["ass_style_families"]
        fonts_dir = ASSETS_DIR / "fonts"

        for tid, tpl in tpls.items():
            cands = tpl.get("font_candidates") or []
            self.assertTrue(cands, f"{tid} 缺少 font_candidates")
            self.assertEqual(len(cands), len(set(cands)), f"{tid} font_candidates 存在重复项: {cands}")
            self.assertTrue((fonts_dir / cands[0]).is_file(), f"{tid} 主字体不存在: {cands[0]}")

            ass_style = str(tpl.get("ass_style") or "")
            parts = [p.strip() for p in ass_style.split(",")]
            self.assertGreater(len(parts), 1, f"{tid} ass_style 格式异常: {ass_style}")
            ass_fam = parts[1]
            self.assertIn(ass_fam, ass_map, f"{tid} ass_style 字体族未在 font_aliases.json 映射: {ass_fam}")
            expected_file = Path(ass_map[ass_fam]["file"]).name
            self.assertEqual(cands[0], expected_file, f"{tid} font_candidates[0] 与 ass_style 冲突")

            fs = tpl.get("font_substitution")
            if isinstance(fs, dict):
                self.assertEqual(fs.get("delivered_file"), expected_file, f"{tid} delivered_file 与 ass_style 冲突")
                self.assertTrue((fonts_dir / fs["delivered_file"]).is_file(), f"{tid} delivered_file 文件不存在")
                self.assertTrue(
                    str(fs.get("delivered_font") or "").startswith(ass_fam.split(" Heavy")[0]),
                    f"{tid} delivered_font 与 ass_style 冲突: {fs.get('delivered_font')} vs {ass_fam}",
                )

    def test_cantonese_ten_chars_zero_tofu_across_all_primary_fonts(self):
        cantonese_10 = "佢冇咗哋啲喺嘅嘢嚟𠮶"
        primaries = (
            "AlimamaShuHeiTi-Bold.otf",
            "SmileySans-Oblique.ttf",
            "SourceHanSerifCN-Bold.otf",
            "SourceHanSerifCN-Heavy.otf",
            "MaShanZheng-Regular.ttf",
        )
        for fn in primaries:
            fp = str(ASSETS_DIR / "fonts" / fn)
            rep = GF.require_coverage([("line_1", cantonese_10)], fp)
            self.assertEqual(rep["missing"], [], f"{fn} 覆盖后仍有缺字: {rep['missing']}")
            for ch in cantonese_10:
                font = GF.glyph_font_for(ch, fp, 64)
                probe = _render_probe_bytes(font, ch)
                self.assertTrue(any(probe), f"{fn} 下「{ch}」渲染为空白")
                tofu = _render_probe_bytes(font, "\ufffe")
                self.assertNotEqual(probe, tofu, f"{fn} 下「{ch}」渲染成豆腐块")

    def test_alimama_shuheiti_not_blocked_and_full_4_layer_fallback_chain_present(self):
        self.assertFalse(GF._is_disallowed_private_font("AlimamaShuHeiTi-Bold.otf"))
        alimama_path = (ASSETS_DIR / "fonts" / "AlimamaShuHeiTi-Bold.otf").resolve()
        self.assertFalse(GF._is_disallowed_private_font(str(alimama_path)))

        ref = GF.resolve_font_ref("AlimamaShuHeiTi-Bold.otf")
        self.assertIsNotNone(ref)
        self.assertEqual(ref.filename, "AlimamaShuHeiTi-Bold.otf")
        self.assertEqual(Path(ref.path).resolve(), alimama_path)

        GF.glyph_fallback_chain.cache_clear()
        chain = GF.glyph_fallback_chain(strict=True)
        self.assertEqual(len(chain), 4)
        self.assertEqual(
            [r.filename for r in chain],
            [
                "SourceHanSerifCN-Heavy.otf",
                "SourceHanSerifCN-Bold.otf",
                "AlimamaShuHeiTi-Bold.otf",
                "PlangothicP1-Regular.ttf",
            ],
        )

        for priv in (
            "STHeiti Medium.ttc",
            "STHeiti Light.ttc",
            "Heiti SC.ttc",
            "Heiti.ttc",
            "/System/Library/Fonts/STHeiti Medium.ttc",
            r"C:\Windows\Fonts\simhei.ttf",
            "PingFang.ttc",
        ):
            self.assertTrue(GF._is_disallowed_private_font(priv), f"应拦截系统私有字体: {priv}")
            self.assertIsNone(GF.resolve_font_ref(priv), f"不应解析系统私有字体: {priv}")

    def test_symlink_to_private_font_non_font_ext_and_jianying_traversal_blocked(self):
        real_open = ASSETS_DIR / "fonts" / "AlimamaShuHeiTi-Bold.otf"

        # 1. 若宿主机存在 macOS 私有字体，实测符号链接伪装命名拦截
        sys_stheiti = Path("/System/Library/Fonts/STHeiti Medium.ttc")
        if sys_stheiti.is_file():
            for alias in ("safe_open_font.ttc", "AlimamaShuHeiTi-Fake.ttc"):
                link = self.root / alias
                link.symlink_to(sys_stheiti)
                self.assertTrue(GF._is_disallowed_private_font(str(link)), f"符号链接指向系统字体未被拦截: {alias}")
                self.assertIsNone(GF.resolve_font_ref(str(link)), f"resolve_font_ref 放行了系统字体符号链接: {alias}")

        # 2. 跨平台可测：模拟 /Library/Fonts、本地私有 local_assets、以及真实文件名命中黑名单的符号链接
        sim_lib_fonts = self.root / "sim" / "Library" / "Fonts"
        sim_lib_fonts.mkdir(parents=True)
        sim_lib_font = sim_lib_fonts / "CustomLib.ttf"
        shutil.copy2(real_open, sim_lib_font)
        link_lib = self.root / "AlimamaShuHeiTi-SpoofLib.ttf"
        link_lib.symlink_to(sim_lib_font)
        self.assertTrue(GF._is_disallowed_private_font(str(link_lib)))
        self.assertIsNone(GF.resolve_font_ref(str(link_lib)))

        priv_named = self.root / "STHeiti Medium.ttc"
        shutil.copy2(real_open, priv_named)
        link_named = self.root / "safe_alias_font.ttc"
        link_named.symlink_to(priv_named)
        self.assertTrue(GF._is_disallowed_private_font(str(link_named)))
        self.assertIsNone(GF.resolve_font_ref(str(link_named)))

        loc_dir = self.root / "priv_local"
        loc_font = loc_dir / "fonts" / "CustomLocal.ttf"
        loc_font.parent.mkdir(parents=True)
        shutil.copy2(real_open, loc_font)
        link_loc = self.root / "safe_local_alias.ttf"
        link_loc.symlink_to(loc_font)
        orig_env = os.environ.get("SVS_LOCAL_ASSETS_DIR")
        os.environ["SVS_LOCAL_ASSETS_DIR"] = str(loc_dir)
        try:
            self.assertTrue(GF._is_disallowed_private_font(str(link_loc)))
            self.assertIsNone(GF.resolve_font_ref(str(link_loc)))
        finally:
            if orig_env is None:
                os.environ.pop("SVS_LOCAL_ASSETS_DIR", None)
            else:
                os.environ["SVS_LOCAL_ASSETS_DIR"] = orig_env

        # 3. 非字体扩展名（.wav / .json）必须拒绝
        real_wav = ASSETS_DIR / "sound_vibe" / "sfx" / "style_01_ui.wav"
        self.assertTrue(real_wav.is_file())
        for bad_ext in (
            "assets/fonts/../sound_vibe/sfx/style_01_ui.wav",
            str(real_wav),
            str(ASSETS_DIR / "fonts" / "font_aliases.json"),
        ):
            self.assertTrue(GF._is_disallowed_private_font(bad_ext), f"应拒绝非字体文件: {bad_ext}")
            self.assertIsNone(GF.resolve_font_ref(bad_ext), f"resolve_font_ref 应拒绝非字体文件: {bad_ext}")

        # 4. fonts/jianying 相对路径穿越与非随仓外部目录（not_fonts/ / other_dir/）必须精准拒绝
        for bad_trav in (
            "fonts/../fonts/jianying/CustomProprietary.ttf",
            "empty_local/fonts/jianying/custom_jy.ttf",
        ):
            self.assertTrue(GF._is_disallowed_private_font(bad_trav))
            self.assertIsNone(GF.resolve_font_ref(bad_trav))

        not_fonts = self.root / "not_fonts"
        not_fonts.mkdir()
        evil_ttf = not_fonts / "evil_commercial.ttf"
        copied_open = not_fonts / "AlimamaShuHeiTi-Bold.otf"
        shutil.copy2(real_open, evil_ttf)
        shutil.copy2(real_open, copied_open)
        self.assertTrue(GF._is_disallowed_private_font(str(evil_ttf)))
        self.assertIsNone(GF.resolve_font_ref(str(evil_ttf)))
        self.assertIsNone(GF.resolve_font_ref(str(copied_open)))

        iso_assets = self.root / "iso_assets"
        (iso_assets / "fonts" / "jianying").mkdir(parents=True)
        (iso_assets / "other_dir").mkdir(parents=True)
        jy_ttf = iso_assets / "fonts" / "jianying" / "CustomProprietary.ttf"
        other_ttf = iso_assets / "other_dir" / "Custom.ttf"
        shutil.copy2(real_open, jy_ttf)
        shutil.copy2(real_open, other_ttf)
        with mock.patch.object(GF, "ASSETS_DIR", iso_assets):
            self.assertIsNone(GF.resolve_font_ref("CustomProprietary.ttf"))
            self.assertIsNone(GF.resolve_font_ref(str(jy_ttf)))
            self.assertIsNone(GF.resolve_font_ref(str(other_ttf)))

    def test_primary_ref_load_font_ref_and_glyph_font_for_block_private_symlinks_and_spoofs(self):
        real_open = ASSETS_DIR / "fonts" / "AlimamaShuHeiTi-Bold.otf"
        real_wav = ASSETS_DIR / "sound_vibe" / "sfx" / "style_01_ui.wav"
        fonts_root = (ASSETS_DIR / "fonts").resolve()

        # 1. 非随仓外部目录（含正版改名 evil_commercial.ttf 与拷贝正版到 not_fonts/）必须全部拒绝
        not_fonts = self.root / "not_fonts"
        not_fonts.mkdir()
        evil_ttf = not_fonts / "evil_commercial.ttf"
        copied_open = not_fonts / "AlimamaShuHeiTi-Bold.otf"
        shutil.copy2(real_open, evil_ttf)
        shutil.copy2(real_open, copied_open)

        # 2. 模拟私有 /Library/Fonts 目录及一级/二级符号链接
        sim_lib = self.root / "sim" / "Library" / "Fonts"
        sim_lib.mkdir(parents=True)
        sim_priv = sim_lib / "PrivateSans.ttc"
        shutil.copy2(real_open, sim_priv)
        lvl1 = self.root / "lvl1.ttc"
        lvl1.symlink_to(sim_priv)
        lvl2 = self.root / "AlimamaShuHeiTi-Lvl2.ttc"
        lvl2.symlink_to(lvl1)

        blocked_targets = [str(evil_ttf), str(copied_open), str(sim_priv), str(lvl1), str(lvl2)]
        sys_stheiti = Path("/System/Library/Fonts/STHeiti Medium.ttc")
        if sys_stheiti.is_file():
            sys_link = self.root / "safe_open_font.ttc"
            sys_link.symlink_to(sys_stheiti)
            sys_lvl2 = self.root / "AlimamaShuHeiTi-SysLvl2.ttc"
            sys_lvl2.symlink_to(sys_link)
            blocked_targets.extend([str(sys_stheiti), str(sys_link), str(sys_lvl2)])

        for target in blocked_targets:
            self.assertTrue(GF._is_disallowed_private_font(target), f"应判定为禁止字体: {target}")
            self.assertIsNone(GF.primary_ref(target), f"primary_ref 放行了非法字体: {target}")
            with self.assertRaises(GF.GlyphCoverageError, msg=f"load_font_ref 应抛 GlyphCoverageError: {target}"):
                GF.load_font_ref(target, 0, 36)
            loaded = GF.glyph_font_for("中", target, 36)
            loaded_path = Path(getattr(loaded, "path", "")).resolve()
            self.assertTrue(
                loaded_path.is_relative_to(fonts_root) and not loaded_path.is_relative_to(fonts_root / "jianying"),
                f"glyph_font_for 未安全回退到随仓开源字体: {loaded_path}",
            )
            self.assertNotIn("STHeiti", loaded_path.name)
            ref, _via = GF.font_for_char("中", target)
            self.assertIsNotNone(ref)
            self.assertTrue(Path(ref.path).resolve().is_relative_to(fonts_root))

        # 3. 随仓内被投毒放入的 .wav 改名或族名自洽失败文件也必须被拦截
        iso_assets = self.root / "iso_spoof_assets"
        (iso_assets / "fonts").mkdir(parents=True)
        wav_as_font = iso_assets / "fonts" / "AlimamaShuHeiTi_audio.ttf"
        shutil.copy2(real_wav, wav_as_font)
        msz_as_ali = iso_assets / "fonts" / "AlimamaShuHeiTi_spoofed.ttf"
        shutil.copy2(ASSETS_DIR / "fonts" / "MaShanZheng-Regular.ttf", msz_as_ali)
        with mock.patch.object(GF, "ASSETS_DIR", iso_assets):
            for bad_bundled in (wav_as_font, msz_as_ali):
                self.assertTrue(GF._is_disallowed_private_font(str(bad_bundled)))
                self.assertIsNone(GF.primary_ref(str(bad_bundled)))
                with self.assertRaises(GF.GlyphCoverageError):
                    GF.load_font_ref(str(bad_bundled), 0, 36)

        # 4. 对照组：真实随仓主字体仍正常通过
        self.assertIsNotNone(GF.primary_ref(str(real_open)))
        ok_font = GF.load_font_ref(str(real_open), 0, 40)
        self.assertEqual(Path(ok_font.path).name, "AlimamaShuHeiTi-Bold.otf")


if __name__ == "__main__":
    unittest.main()
