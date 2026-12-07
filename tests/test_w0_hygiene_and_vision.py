#!/usr/bin/env python3
"""Wave 0 (W0.5) 回归测试：
1. 核心脚本单案硬编码清零与通用规则回归（director_plan / broll_match / broll_semantics / step6_packaging / script_polish）
2. 公共中文词界截断与尾虚词剥离模块 `text_utils.py` 及其 4 个消费方接入一致性
3. `broll_semantics.py` 薄兼容转发层与 `broll_match.py` 归并验证
4. 跨平台视觉后端 `vision_backend.py`（macOS Apple Vision 透出 eyeMetrics/mouthOpenRatio + 非 macOS 优雅调度与降级）
5. `.claude/skills/` 声音子技能与 `short-video-studio/subskills/audio-tools/` 响度门禁口径统一与分发完整性
"""

from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "short-video-studio" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import broll_match as BM
import broll_semantics as BS
import code_video_spec as CVS
import director_plan as DP
import knowledge_animator as KA
import script_polish as SP
import step6_packaging as S6
import step9_title_cover as S9
import text_utils as TU
import vision_backend as VB


def _make_dummy_image(path: Path, size: tuple[int, int] = (320, 240)) -> Path:
    im = Image.new("RGB", size, (40, 80, 120))
    im.save(path, format="PNG")
    return path


class TestW0HygieneNoSingleCaseHardcoding(unittest.TestCase):
    """验证 5 份核心脚本清零单案硬编码、无隐私路径泄漏且通用规则回归正常。"""

    TARGET_SCRIPTS = (
        SCRIPTS_DIR / "director_plan.py",
        SCRIPTS_DIR / "broll_match.py",
        SCRIPTS_DIR / "broll_semantics.py",
        SCRIPTS_DIR / "step6_packaging.py",
        SCRIPTS_DIR / "script_polish.py",
    )

    FORBIDDEN_SINGLE_CASE_TOKENS = (
        "夫妻店到",
        "雇人断层",
        "点赞茶楼",
        "茶华楼",
        "茶華楼",
        "DIANZAN",
        "泰然食集",
        "牛哥",
        "干炒蚝",
        "桑拿鸡",
        "蒸汽石锅粥",
        "桑拿火锅",
        "k我记得到",
        "再一次唔好卡o",
        "冇冇冇所以我占我",
        "三百万",
    )

    def test_no_single_case_tokens_or_private_paths_in_core_scripts(self) -> None:
        private_prefixes = ("/" + "Users/", "/home/")
        for path in self.TARGET_SCRIPTS:
            src = path.read_text(encoding="utf-8")
            for tok in self.FORBIDDEN_SINGLE_CASE_TOKENS:
                self.assertNotIn(
                    tok,
                    src,
                    msg=f"单案硬编码词 {tok!r} 不应再出现在 {path.name}",
                )
            for pfx in private_prefixes:
                self.assertNotIn(
                    pfx,
                    src,
                    msg=f"个人路径前缀 {pfx!r} 不应出现在 {path.name}",
                )

    def test_director_plan_generic_cta_and_placeholder_rules(self) -> None:
        # 各类商业场所名紧跟“点赞/點讚”时不得误判为互动 CTA
        for venue_phrase in (
            "点赞茶楼",
            "點讚茶樓",
            "點讚 餐廳",
            "点赞门店",
            "点赞店",
            "点赞咖啡馆",
            "点赞汽修厂",
            "点赞工坊",
        ):
            self.assertIsNone(
                DP._CTA.search(venue_phrase),
                msg=f"商号短语 {venue_phrase!r} 不应误触发 CTA",
            )

        # 真实互动 CTA 必须稳定触发
        for real_cta in (
            "记得点赞支持",
            "记得點讚支持",
            "点赞一下吧",
            "点赞进店看实景",
            "欢迎在评论区留言",
        ):
            self.assertIsNotNone(
                DP._CTA.search(real_cta),
                msg=f"真实互动号召 {real_cta!r} 应触发 CTA",
            )

        # 通用占位骨架拦截
        self.assertIsNotNone(DP._contains_frame8_marker({"headline": "01/02/03"}))
        self.assertIsNotNone(DP._contains_frame8_marker({"note": "TODO fill copy"}))
        self.assertIsNotNone(DP._contains_frame8_marker({"headline": "通用黑卡"}))
        self.assertIsNone(DP._contains_frame8_marker({"headline": "实木工艺拆解", "items": ["防潮封边", "静音铰链"]}))

    def test_script_polish_generic_suspect_detection(self) -> None:
        self.assertTrue(SP._suspects("三二一", 1.0))
        self.assertTrue(SP._suspects("再来一次唔好卡壳", 2.5))
        self.assertTrue(SP._suspects("就是就是这样做的", 2.0))
        self.assertEqual(SP._suspects("这家门店占地六百平，主营手工现做点心", 4.5), [])


class TestW0TextUtils(unittest.TestCase):
    """验证公共中文词界截断、尾虚词剥离、标点清理及 4 个消费模块接入。"""

    def test_tokenize_preserves_number_units(self) -> None:
        toks = TU.tokenize_zh("3步搞定600平门店，效率提升78%达60fps")
        for expected in ("3步", "600平", "78%", "60fps"):
            self.assertIn(expected, toks, msg=f"数字+量词 {expected!r} 不应被拆散: {toks}")

    def test_strip_dangling_tail_and_exceptions(self) -> None:
        self.assertEqual(TU.strip_dangling_tail("空间采光的"), "空间采光")
        self.assertEqual(TU.strip_dangling_tail("现场现做嘅啦"), "现场现做")
        self.assertEqual(TU.strip_dangling_tail("工艺细节非常"), "工艺细节")
        self.assertEqual(TU.strip_dangling_tail("核心方案可以"), "核心方案")
        # 合法成语与成词“真”必须受保护
        self.assertEqual(TU.strip_dangling_tail("实事求是"), "实事求是")
        self.assertEqual(TU.strip_dangling_tail("高保真"), "高保真")
        self.assertEqual(TU.strip_dangling_tail("做事认真"), "做事认真")
        # 孤立副词尾“真”应当剥离
        self.assertEqual(TU.strip_dangling_tail("效果真"), "效果")
        # extra_chars 应在默认或指定 tail_chars 基础上追加剥离字符
        self.assertEqual(TU.strip_dangling_tail("效果稳阵㗎"), "效果稳阵㗎")
        self.assertEqual(TU.strip_dangling_tail("效果稳阵㗎", extra_chars="㗎"), "效果稳阵")
        self.assertEqual(
            TU.strip_dangling_tail("效果稳阵的咯", tail_chars={"的"}, extra_chars={"咯"}),
            "效果稳阵",
        )

    def test_cut_at_word_boundary_and_semantic_trim(self) -> None:
        # “核心3步提效”在 max_chars=3 处不能把 “3步” 劈成 “3”；在 max_chars=4 处应完整保留 “核心3步”
        self.assertEqual(TU.cut_at_word_boundary("核心3步提效", 3, min_chars=2, strip_tail=True), "核心")
        self.assertEqual(TU.cut_at_word_boundary("核心3步提效", 4, min_chars=2, strip_tail=True), "核心3步")

        # 截断后尾部悬空虚词一并剥离
        cut2 = TU.cut_at_word_boundary("极简设计非常耐看", 6, min_chars=2, strip_tail=True)
        self.assertFalse(cut2.endswith(("非", "非常", "的", "很")))
        self.assertLessEqual(len(cut2), 6)

        # 标点剥离保留高亮方括号
        self.assertEqual(TU.strip_trailing_punct("核心亮点[降本增效。]"), "核心亮点[降本增效]")
        self.assertEqual(TU.strip_trailing_punct("完整短句！！"), "完整短句")

        # 双行均衡拆分
        lines = TU.split_balanced_lines("3步升级线下体验空间", max_chars=6)
        self.assertTrue(1 <= len(lines) <= 2)
        for ln in lines:
            self.assertFalse(ln.endswith(("的", "了", "非常")))

    def test_four_consumers_use_shared_text_utils(self) -> None:
        for fname in (
            "step6_packaging.py",
            "step9_title_cover.py",
            "knowledge_animator.py",
            "code_video_spec.py",
        ):
            src = (SCRIPTS_DIR / fname).read_text(encoding="utf-8")
            self.assertIn("from text_utils import", src, msg=f"{fname} 应接入公共 text_utils")

        # 逐一调用消费方包装函数确保行为与 text_utils 一致
        self.assertEqual(S6._strip_flower_bad_tail("手工现做嘅"), "手工现做")
        self.assertEqual(S6._trim_giant_phrase("实景工艺的", max_chars=5), "实景工艺")
        self.assertEqual(S9._strip_cover_dangling_tail("核心方案非常"), "核心方案")
        self.assertLessEqual(len(S9._semantic_phrase_trim("实木封边工艺细节非常讲究", max_chars=8)), 8)
        self.assertEqual(KA._strip_dangling_tail("系统设计真的"), "系统设计")
        self.assertEqual(KA.strip_trailing_subtitle_punct("只看[关键数据。]"), "只看[关键数据]")
        self.assertLessEqual(len(CVS.extract_scene_clause("其实，这套工艺能帮门店省下三成耗材成本", max_chars=10)), 10)


class TestW0BrollSemanticsConsolidation(unittest.TestCase):
    """验证 broll_semantics.py 薄转发层兼容导入与 broll_match.py 归并功能。"""

    def test_broll_semantics_reexports_broll_match_symbols(self) -> None:
        for name in (
            "HIT",
            "WEAK",
            "KIND_CN",
            "_CONCEPTS",
            "concepts_of",
            "concepts_detail",
            "describe_clip",
            "score_clip",
            "relate",
            "legacy_score",
            "summarize",
            "evaluate_edl",
        ):
            self.assertTrue(hasattr(BS, name), msg=f"broll_semantics 缺少兼容导出 {name}")
            self.assertIs(
                getattr(BS, name),
                getattr(BM, name),
                msg=f"broll_semantics.{name} 应直接转发 broll_match.{name}",
            )

    def test_generic_exterior_signboard_ocr_suppressed_without_hardcoding(self) -> None:
        # 使用全新虚构商号与菜品词验证通用外景看板抑制规则（零硬编码）
        exterior_clip = {
            "id": "ext_01",
            "semantic_tags": [
                "店面",
                "店招",
                "门店外景",
                "街道",
                "空镜特写",
                "【虚构食府",
                "BRANDX",
                "炭火烤羊",
                "招牌早茶",
            ],
            "ocr_texts": [{"text": "虚构食府 招牌早茶 炭火烤羊"}],
        }
        desc = BM.describe_clip(exterior_clip)
        self.assertEqual(desc, BS.describe_clip(exterior_clip))
        self.assertNotIn("招牌早茶", desc)
        self.assertNotIn("炭火烤羊", desc)
        self.assertNotIn("BRANDX", desc)
        res = BM.score_clip("现做手工早茶点心上桌", exterior_clip)
        self.assertEqual(res["tier"], BM.TIER_NONE)
        self.assertEqual(res["hits"], [])

        # 若有明确内景/菜品画面描述，不应误杀
        interior_clip = {
            "id": "int_01",
            "description": "热气腾腾的早茶蒸笼端上餐桌",
            "semantic_tags": ["门店外景", "早茶"],
        }
        res_in = BM.score_clip("现做手工早茶点心上桌", interior_clip)
        self.assertEqual(res_in["tier"], BM.TIER_HIT)

    def test_merged_cross_industry_concepts_and_edl_eval(self) -> None:
        clip = {
            "id": "c_office",
            "clip_id": "c_office",
            "track_role": "b_roll",
            "media_path": "office_meeting.mp4",
            "description": "团队在会议室核对合同清单与项目报表",
            "scene_tags_zh": ["会议室", "合同", "报表"],
        }
        rel = BS.relate("今天在会议室逐项核对合同与报表", clip)
        self.assertEqual(rel["verdict"], BM.TIER_HIT)
        self.assertGreaterEqual(rel["score"], BM.HIT)

        edl = {"clips": [{**clip, "sentence_id": "s1", "sentence_text": "今天在会议室逐项核对合同与报表"}]}
        rows = BS.evaluate_edl(edl)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["verdict"], BM.TIER_HIT)
        summary = BS.summarize(rows)
        self.assertEqual(summary["hit"], 1)
        self.assertEqual(summary["hit_ratio"], 1.0)


class TestW0VisionBackend(unittest.TestCase):
    """验证跨平台 vision_backend 接口：macOS 透出 eyeMetrics/mouthOpenRatio + 非 macOS 优雅调度与降级。"""

    def test_get_backend_info_structure_and_no_torch(self) -> None:
        info = VB.get_backend_info()
        self.assertIn("platform", info)
        self.assertIn("is_macos", info)
        self.assertIn("active_backends", info)
        self.assertIn("capabilities", info)
        self.assertIs(info["torch_required"], False)
        for cap_key in ("faces", "ocr", "portrait_segmentation"):
            self.assertIn(cap_key, info["active_backends"])

    def test_macos_dispatch_exposes_eye_and_mouth_ratios_and_ocr_and_seg(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            img1 = _make_dummy_image(Path(td) / "f1.png")
            img2 = _make_dummy_image(Path(td) / "f2.png")
            out_mask = Path(td) / "mask.png"

            fake_vi = types.ModuleType("vision_inspector")

            def _fake_inspect(paths):
                res = {}
                for idx, p in enumerate(paths):
                    if idx == 0:
                        # 模拟 vision_inspector 既有下划线字段（由 Swift eyeMetrics / mouthOpenRatio 产出）
                        res[str(p)] = {
                            "backend": "apple_vision",
                            "width": 320,
                            "height": 240,
                            "faces": [
                                {
                                    "x": 0.25,
                                    "y": 0.15,
                                    "w": 0.30,
                                    "h": 0.40,
                                    "eye_cx": 0.40,
                                    "eye_cy": 0.28,
                                    "eye_open_ratio": 0.31,
                                    "mouth_open_ratio": 0.42,
                                }
                            ],
                            "texts": [
                                {"x": 0.1, "y": 0.8, "w": 0.5, "h": 0.1, "text": "核心卖点", "conf": 0.96}
                            ],
                        }
                    else:
                        # 同时验证兼容驼峰 eyeMetrics / mouthOpenRatio 输入
                        res[str(p)] = {
                            "backend": "apple_vision",
                            "width": 320,
                            "height": 240,
                            "faces": [
                                {
                                    "bbox": {"x": 0.2, "y": 0.2, "w": 0.25, "h": 0.35},
                                    "eyeMetrics": {"cx": 0.32, "cy": 0.31, "openRatio": 0.27},
                                    "mouthOpenRatio": 0.18,
                                }
                            ],
                            "texts": [],
                        }
                return res

            def _fake_seg(in_p, dst_p):
                arr = np.zeros((240, 320), dtype=np.uint8)
                arr[40:200, 80:240] = 255
                Image.fromarray(arr, mode="L").save(dst_p)
                return True

            fake_vi.inspect_images = _fake_inspect  # type: ignore[attr-defined]
            fake_vi.segment_person_mask = _fake_seg  # type: ignore[attr-defined]

            with (
                mock.patch.object(VB.platform, "system", return_value="Darwin"),
                mock.patch.dict(os.environ, {"SVS_VISION_BACKEND": ""}),
                mock.patch.dict(sys.modules, {"vision_inspector": fake_vi}),
            ):
                single = VB.detect_faces(img1)
                self.assertTrue(single["ok"])
                self.assertEqual(single["backend"], "apple_vision")
                self.assertEqual(len(single["faces"]), 1)
                f0 = single["faces"][0]
                self.assertAlmostEqual(f0["eye_open_ratio"], 0.31, places=3)
                self.assertAlmostEqual(f0["mouth_open_ratio"], 0.42, places=3)
                self.assertAlmostEqual(f0["landmarks"]["eye_cx"], 0.40, places=3)
                self.assertAlmostEqual(f0["landmarks"]["eye_cy"], 0.28, places=3)
                self.assertEqual(f0["bbox"], {"x": 0.25, "y": 0.15, "w": 0.3, "h": 0.4})

                batch = VB.detect_faces([img1, img2])
                self.assertTrue(batch["ok"])
                self.assertEqual(len(batch["frames"]), 2)
                self.assertEqual(len(batch["faces"]), 2)
                self.assertAlmostEqual(batch["faces"][1]["eye_open_ratio"], 0.27, places=3)
                self.assertAlmostEqual(batch["faces"][1]["mouth_open_ratio"], 0.18, places=3)

                ocr = VB.run_ocr(img1)
                self.assertTrue(ocr["ok"])
                self.assertEqual(ocr["backend"], "apple_vision")
                self.assertEqual(ocr["full_text"], "核心卖点")
                self.assertAlmostEqual(ocr["texts"][0]["confidence"], 0.96, places=2)

                seg = VB.segment_portrait(img1, out_mask)
                self.assertTrue(seg["ok"])
                self.assertEqual(seg["backend"], "apple_vision")
                self.assertTrue(out_mask.is_file())
                self.assertGreater(seg["foreground_ratio"], 0.2)

    def test_non_macos_dispatches_rapidocr_mediapipe_yunet_modnet(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            img = _make_dummy_image(Path(td) / "linux_frame.png", size=(400, 200))
            out_mask = Path(td) / "modnet_mask.png"
            fake_yunet_model = Path(td) / "face_detection_yunet_2023mar.onnx"
            fake_yunet_model.write_bytes(b"onnx-stub")
            fake_modnet_model = Path(td) / "modnet_photographic.onnx"
            fake_modnet_model.write_bytes(b"onnx-stub")

            # 1) RapidOCR mock
            fake_rapid = types.ModuleType("rapidocr_onnxruntime")

            class _FakeRapidOCR:
                def __call__(self, path_str):
                    poly = [[40.0, 20.0], [200.0, 20.0], [200.0, 60.0], [40.0, 60.0]]
                    return ([[poly, "实测文案", 0.93]], [0.01])

            fake_rapid.RapidOCR = _FakeRapidOCR  # type: ignore[attr-defined]

            # 2) MediaPipe FaceMesh mock (468 关键点 EAR/MAR 计算)
            class _Pt:
                def __init__(self, x: float, y: float) -> None:
                    self.x = x
                    self.y = y

            lms = [_Pt(0.5, 0.5) for _ in range(468)]
            # 左眼 33/133 水平、159/145 垂直；右眼 362/263 水平、386/374 垂直
            lms[33], lms[133] = _Pt(0.35, 0.35), _Pt(0.45, 0.35)
            lms[159], lms[145] = _Pt(0.40, 0.32), _Pt(0.40, 0.38)
            lms[362], lms[263] = _Pt(0.55, 0.35), _Pt(0.65, 0.35)
            lms[386], lms[374] = _Pt(0.60, 0.32), _Pt(0.60, 0.38)
            # 内唇 78/308 水平、13/14 垂直
            lms[78], lms[308] = _Pt(0.42, 0.65), _Pt(0.58, 0.65)
            lms[13], lms[14] = _Pt(0.50, 0.61), _Pt(0.50, 0.69)

            class _FakeFaceMesh:
                def __init__(self, **kwargs):
                    self.kwargs = kwargs

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

                def process(self, arr):
                    return types.SimpleNamespace(
                        multi_face_landmarks=[types.SimpleNamespace(landmark=lms)]
                    )

            fake_mp = types.ModuleType("mediapipe")
            fake_mp.solutions = types.SimpleNamespace(  # type: ignore[attr-defined]
                face_mesh=types.SimpleNamespace(FaceMesh=_FakeFaceMesh),
            )

            # 3) OpenCV YuNet mock
            class _FakeYuNetDetector:
                def setInputSize(self, sz):
                    self.sz = sz

                def detect(self, bgr):
                    row = [
                        100.0, 40.0, 120.0, 100.0,  # bbox x, y, w, h
                        180.0, 70.0,                # right eye
                        140.0, 70.0,                # left eye
                        160.0, 95.0,                # nose
                        180.0, 115.0,               # right mouth
                        140.0, 115.0,               # left mouth
                        0.91,                       # confidence
                    ]
                    return 1, np.asarray([row], dtype=np.float32)

            fake_cv2 = types.ModuleType("cv2")
            fake_cv2.FaceDetectorYN = types.SimpleNamespace(  # type: ignore[attr-defined]
                create=lambda *args, **kwargs: _FakeYuNetDetector()
            )

            # 4) MODNet ONNX mock
            class _FakeOrtSession:
                def __init__(self, model_p, providers=None):
                    self.model_p = model_p

                def get_inputs(self):
                    return [types.SimpleNamespace(name="input")]

                def run(self, outputs, feed):
                    matte = np.zeros((1, 1, 512, 512), dtype=np.float32)
                    matte[:, :, 128:384, 128:384] = 1.0
                    return [matte]

            fake_ort = types.ModuleType("onnxruntime")
            fake_ort.InferenceSession = _FakeOrtSession  # type: ignore[attr-defined]

            with (
                mock.patch.object(VB.platform, "system", return_value="Linux"),
                mock.patch.dict(
                    os.environ,
                    {
                        "SVS_VISION_BACKEND": "",
                        "SVS_YUNET_MODEL": str(fake_yunet_model),
                        "SVS_MODNET_MODEL": str(fake_modnet_model),
                    },
                ),
                mock.patch.dict(
                    sys.modules,
                    {
                        "rapidocr_onnxruntime": fake_rapid,
                        "mediapipe": fake_mp,
                        "cv2": fake_cv2,
                        "onnxruntime": fake_ort,
                    },
                ),
            ):
                ocr = VB.run_ocr(img)
                self.assertTrue(ocr["ok"])
                self.assertEqual(ocr["backend"], "rapidocr")
                self.assertEqual(ocr["full_text"], "实测文案")
                self.assertAlmostEqual(ocr["texts"][0]["bbox"]["x"], 0.1, places=3)
                self.assertAlmostEqual(ocr["texts"][0]["bbox"]["w"], 0.4, places=3)

                faces_mp = VB.detect_faces(img)
                self.assertTrue(faces_mp["ok"])
                self.assertEqual(faces_mp["backend"], "mediapipe")
                self.assertEqual(len(faces_mp["faces"]), 1)
                self.assertGreater(faces_mp["faces"][0]["eye_open_ratio"], 0.1)
                self.assertGreater(faces_mp["faces"][0]["mouth_open_ratio"], 0.1)

                faces_yn = VB.detect_faces(img, backend="opencv_yunet")
                self.assertTrue(faces_yn["ok"])
                self.assertEqual(faces_yn["backend"], "opencv_yunet")
                self.assertAlmostEqual(faces_yn["faces"][0]["bbox"]["x"], 0.25, places=3)
                self.assertAlmostEqual(faces_yn["faces"][0]["confidence"], 0.91, places=2)

                seg = VB.segment_portrait(img, out_mask)
                self.assertTrue(seg["ok"])
                self.assertEqual(seg["backend"], "modnet_onnx")
                self.assertTrue(out_mask.is_file())
                self.assertAlmostEqual(seg["foreground_ratio"], 0.25, delta=0.05)

    def test_non_macos_missing_backends_return_structured_diagnostic_without_crash(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            img = _make_dummy_image(Path(td) / "missing.png")
            out_mask = Path(td) / "missing_mask.png"

            with (
                mock.patch.object(VB.platform, "system", return_value="Linux"),
                mock.patch.dict(os.environ, {"SVS_VISION_BACKEND": ""}),
                mock.patch.object(VB, "_has_module", return_value=False),
                mock.patch.object(VB, "_find_model_file", return_value=None),
                mock.patch.dict(
                    sys.modules,
                    {
                        "mediapipe": None,
                        "cv2": None,
                        "rapidocr_onnxruntime": None,
                        "rapidocr": None,
                        "onnxruntime": None,
                    },
                ),
            ):
                info = VB.get_backend_info()
                self.assertFalse(info["is_macos"])
                self.assertEqual(info["active_backends"]["faces"], "unavailable")
                self.assertEqual(info["active_backends"]["ocr"], "unavailable")
                self.assertEqual(info["active_backends"]["portrait_segmentation"], "unavailable")

                faces = VB.detect_faces(img)
                self.assertFalse(faces["ok"])
                self.assertEqual(faces["status"], "unavailable")
                self.assertTrue(faces["diagnostic"])

                ocr = VB.run_ocr(img)
                self.assertFalse(ocr["ok"])
                self.assertEqual(ocr["status"], "unavailable")
                self.assertTrue(ocr["diagnostic"])

                seg = VB.segment_portrait(img, out_mask)
                self.assertFalse(seg["ok"])
                self.assertEqual(seg["status"], "unavailable")
                self.assertTrue(seg["diagnostic"])
                self.assertFalse(out_mask.exists())

            # 缺失文件输入在任意平台均返回结构化 error 而不伪报 ok
            missing_p = Path(td) / "does_not_exist.png"
            err_faces = VB.detect_faces(missing_p)
            self.assertFalse(err_faces["ok"])
            self.assertEqual(err_faces["status"], "error")
            err_ocr = VB.run_ocr(missing_p)
            self.assertFalse(err_ocr["ok"])
            self.assertEqual(err_ocr["status"], "error")
            err_seg = VB.segment_portrait(missing_p, out_mask)
            self.assertFalse(err_seg["ok"])
            self.assertEqual(err_seg["status"], "error")


class TestW0AudioSubskillsAlignment(unittest.TestCase):
    """验证代码响度门禁常量一致性与 subskills/audio-tools/ 可分发脚本完整、无隐私路径泄漏。"""

    SUBSKILL_NAMES = ("audio-mixing", "sfx-sources", "procedural-audio")

    def test_loudness_standard_aligned_across_claude_and_distributable_subskills(self) -> None:
        import common as SVS_COMMON

        self.assertEqual(SVS_COMMON.TARGET_LUFS, -14.0)
        self.assertEqual(SVS_COMMON.TP_MAX_DBTP, -0.5)
        self.assertEqual(SVS_COMMON.MAX_TRUE_PEAK_DBTP, -0.5)
        self.assertEqual(SVS_COMMON.PODCAST_BROADCAST_REF_LUFS, -16.0)

        claude_root = REPO_ROOT / ".claude" / "skills"
        dist_root = REPO_ROOT / "short-video-studio" / "subskills" / "audio-tools"
        docs_to_check = [dist_root / "README.md"]
        for name in self.SUBSKILL_NAMES:
            docs_to_check.append(claude_root / name / "SKILL.md")
            docs_to_check.append(dist_root / name / "SKILL.md")

        for doc_p in docs_to_check:
            if not doc_p.is_file():
                continue
            text = doc_p.read_text(encoding="utf-8")
            self.assertIn("-14.0 LUFS", text, msg=f"{doc_p} 未对齐主仓 -14.0 LUFS 短视频硬门禁")
            self.assertIn("-0.5 dBTP", text, msg=f"{doc_p} 未对齐主仓 -0.5 dBTP 真峰硬门禁")
            self.assertIn("AAC", text, msg=f"{doc_p} 未说明 AAC 真峰回抬防护")
            self.assertIn("-16 LUFS", text, msg=f"{doc_p} 应保留 -16 LUFS 作为播客/广播参考说明")

    def test_distributable_audio_tools_files_complete_and_private_path_free(self) -> None:
        dist_root = REPO_ROOT / "short-video-studio" / "subskills" / "audio-tools"
        expected_code_and_assets = (
            dist_root / "sfx-sources" / "scripts" / "sfx.py",
            dist_root / "procedural-audio" / "requirements.txt",
            dist_root / "procedural-audio" / "scripts" / "audio_kit.py",
            dist_root / "procedural-audio" / "scripts" / "audio_backend.py",
            dist_root / "procedural-audio" / "assets" / "EqualTemperament.scl",
        )
        optional_docs = (
            dist_root / "README.md",
            dist_root / "audio-mixing" / "SKILL.md",
            dist_root / "sfx-sources" / "SKILL.md",
            dist_root / "procedural-audio" / "SKILL.md",
            dist_root / "procedural-audio" / "references" / "setup.md",
        )
        private_prefixes = ("/" + "Users/", "/home/")
        for fp in expected_code_and_assets:
            self.assertTrue(fp.is_file(), msg=f"缺少可分发声音子技能文件: {fp}")
            body = fp.read_text(encoding="utf-8")
            for pfx in private_prefixes:
                self.assertNotIn(pfx, body, msg=f"可分发文件不应包含个人路径 {pfx!r}: {fp}")
        for fp in optional_docs:
            if fp.is_file():
                body = fp.read_text(encoding="utf-8")
                for pfx in private_prefixes:
                    self.assertNotIn(pfx, body, msg=f"可分发文件不应包含个人路径 {pfx!r}: {fp}")


if __name__ == "__main__":
    unittest.main()
