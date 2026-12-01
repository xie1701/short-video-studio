#!/usr/bin/env python3
"""跨平台统一视觉感知抽象层。

统一对外接口：
- `get_backend_info()`：探测当前平台与可用视觉能力（无副作用、零 PyTorch 强依赖）。
- `detect_faces(image_or_frames)`：返回标准化人脸 `bbox`、`landmarks` 以及 `eye_open_ratio` / `mouth_open_ratio`。
- `run_ocr(image_path)`：返回标准化文字框 `bbox`、`text`、`confidence` 与 `full_text`。
- `segment_portrait(image_path, out_mask_path)`：输出前景人像灰度蒙版 PNG。

调度策略：
- macOS 优先调用既有 `vision_inspector.py`（Apple Vision），完整透出 `eyeMetrics` 与 `mouthOpenRatio`。
- 非 macOS 或 Apple Vision 不可用时，优雅探测并调度 RapidOCR (ONNX) / OpenCV YuNet / MediaPipe / MODNet ONNX。
- 缺可选依赖或 ONNX 模型文件时永不抛未捕获异常，统一返回结构化诊断状态。
"""

from __future__ import annotations

import importlib.util
import math
import os
import platform
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

_SCRIPTS_ROOT = Path(__file__).resolve().parent
if str(_SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_ROOT))

_ASSETS_DIR = _SCRIPTS_ROOT.parent / "assets"
_HOME_MODELS_DIR = Path.home() / ".short-video-studio" / "models"


def _has_module(mod_name: str) -> bool:
    try:
        return importlib.util.find_spec(mod_name) is not None
    except Exception:
        return False


def _find_model_file(env_var: str, patterns: Sequence[str]) -> Optional[Path]:
    raw_env = str(os.environ.get(env_var) or "").strip()
    if raw_env:
        p = Path(raw_env).expanduser()
        if p.is_file():
            return p
    search_dirs = (
        _HOME_MODELS_DIR,
        _ASSETS_DIR / "models",
        _SCRIPTS_ROOT.parent / "vendor" / "models",
    )
    for d in search_dirs:
        if not d.is_dir():
            continue
        for pat in patterns:
            hit = next((f for f in sorted(d.glob(pat)) if f.is_file()), None)
            if hit is not None:
                return hit
    return None


def _apple_vision_available() -> Tuple[bool, str]:
    if platform.system() != "Darwin":
        return False, f"non-macOS platform ({platform.system()})"
    cache_dir = Path.home() / ".short-video-studio" / "cache"
    if cache_dir.is_dir():
        for cand in cache_dir.glob("svs_vision_inspector_*"):
            if (
                cand.is_file()
                and not cand.name.endswith((".lock", ".swift", ".tmp"))
                and cand.stat().st_size > 10000
            ):
                return True, "cached Apple Vision CLI available"
    if shutil.which("swiftc"):
        return True, "macOS swiftc available for Apple Vision CLI"
    return False, "macOS swiftc not found and no cached Apple Vision binary"


def _rapidocr_module_name() -> Optional[str]:
    for mod in ("rapidocr_onnxruntime", "rapidocr"):
        if _has_module(mod):
            return mod
    return None


def get_backend_info() -> Dict[str, Any]:
    """返回当前平台与各子能力（人脸、OCR、人像分割）的后端探测与可用性诊断。"""
    sys_name = platform.system()
    is_macos = sys_name == "Darwin"

    apple_ok, apple_reason = _apple_vision_available()
    rapid_mod = _rapidocr_module_name()
    mp_ok = _has_module("mediapipe")
    cv2_ok = _has_module("cv2")
    ort_ok = _has_module("onnxruntime")

    yunet_model = _find_model_file("SVS_YUNET_MODEL", ("*yunet*.onnx", "face_detection_yunet*.onnx"))
    modnet_model = _find_model_file("SVS_MODNET_MODEL", ("*modnet*.onnx", "modnet*.onnx"))

    yunet_ok = bool(cv2_ok and yunet_model is not None)
    if not cv2_ok:
        yunet_reason = "opencv-python (cv2) not installed"
    elif yunet_model is None:
        yunet_reason = "YuNet ONNX model not found (set SVS_YUNET_MODEL or place face_detection_yunet*.onnx in models/)"
    else:
        yunet_reason = f"ready ({yunet_model.name})"

    modnet_ok = bool(ort_ok and modnet_model is not None)
    if not ort_ok:
        modnet_reason = "onnxruntime not installed"
    elif modnet_model is None:
        modnet_reason = "MODNet ONNX model not found (set SVS_MODNET_MODEL or place modnet*.onnx in models/)"
    else:
        modnet_reason = f"ready ({modnet_model.name})"

    if apple_ok:
        faces_active = "apple_vision"
        ocr_active = "apple_vision"
        seg_active = "apple_vision"
    else:
        if mp_ok:
            faces_active = "mediapipe"
        elif yunet_ok:
            faces_active = "opencv_yunet"
        else:
            faces_active = "unavailable"

        ocr_active = "rapidocr" if rapid_mod else "unavailable"

        if modnet_ok:
            seg_active = "modnet_onnx"
        elif mp_ok:
            seg_active = "mediapipe"
        else:
            seg_active = "unavailable"

    return {
        "platform": sys_name,
        "is_macos": is_macos,
        "active_backends": {
            "faces": faces_active,
            "ocr": ocr_active,
            "portrait_segmentation": seg_active,
        },
        "capabilities": {
            "apple_vision": {"available": apple_ok, "reason": apple_reason},
            "rapidocr": {
                "available": bool(rapid_mod),
                "module": rapid_mod,
                "reason": f"ready ({rapid_mod})" if rapid_mod else "rapidocr_onnxruntime not installed",
            },
            "mediapipe": {
                "available": mp_ok,
                "reason": "ready" if mp_ok else "mediapipe not installed",
            },
            "opencv_yunet": {
                "available": yunet_ok,
                "cv2_installed": cv2_ok,
                "model_path": str(yunet_model) if yunet_model else None,
                "reason": yunet_reason,
            },
            "modnet_onnx": {
                "available": modnet_ok,
                "onnxruntime_installed": ort_ok,
                "model_path": str(modnet_model) if modnet_model else None,
                "reason": modnet_reason,
            },
        },
        "torch_required": False,
    }


def _read_image_size(path: Path) -> Tuple[int, int]:
    try:
        from PIL import Image, ImageOps

        with Image.open(path) as im:
            im_t = ImageOps.exif_transpose(im)
            return int(im_t.width), int(im_t.height)
    except Exception:
        return 0, 0


def _clamp01(v: Any, default: float = 0.0) -> float:
    try:
        fv = float(v)
        if not math.isfinite(fv):
            return default
        return round(max(0.0, min(1.0, fv)), 4)
    except (TypeError, ValueError):
        return default


def _to_float_or_none(v: Any) -> Optional[float]:
    if v is None:
        return None
    try:
        fv = float(v)
        return round(fv, 4) if math.isfinite(fv) else None
    except (TypeError, ValueError):
        return None


def _normalize_bbox(raw: Any) -> Dict[str, float]:
    if not isinstance(raw, dict):
        return {"x": 0.0, "y": 0.0, "w": 0.0, "h": 0.0}
    return {
        "x": _clamp01(raw.get("x", 0.0)),
        "y": _clamp01(raw.get("y", 0.0)),
        "w": _clamp01(raw.get("w", 0.0)),
        "h": _clamp01(raw.get("h", 0.0)),
    }


def _normalize_apple_face(raw: Dict[str, Any]) -> Dict[str, Any]:
    """将 Apple Vision 单张人脸结果标准化，完整透出 eye_open_ratio 与 mouth_open_ratio。"""
    bbox = _normalize_bbox(raw.get("bbox") if isinstance(raw.get("bbox"), dict) else raw)
    eye_metrics = raw.get("eyeMetrics") if isinstance(raw.get("eyeMetrics"), dict) else {}
    eye_cx = _to_float_or_none(raw.get("eye_cx", eye_metrics.get("cx")))
    eye_cy = _to_float_or_none(raw.get("eye_cy", eye_metrics.get("cy")))
    eye_open = _to_float_or_none(
        raw.get("eye_open_ratio", eye_metrics.get("openRatio", eye_metrics.get("eye_open_ratio")))
    )
    mouth_open = _to_float_or_none(raw.get("mouth_open_ratio", raw.get("mouthOpenRatio")))

    landmarks: Dict[str, Any] = {}
    if isinstance(raw.get("landmarks"), dict):
        landmarks.update(raw["landmarks"])
    if eye_cx is not None:
        landmarks["eye_cx"] = eye_cx
    if eye_cy is not None:
        landmarks["eye_cy"] = eye_cy

    return {
        "bbox": bbox,
        "landmarks": landmarks,
        "eye_cx": eye_cx,
        "eye_cy": eye_cy,
        "eye_open_ratio": eye_open,
        "mouth_open_ratio": mouth_open,
        "confidence": _clamp01(raw.get("confidence", 1.0), default=1.0),
    }


def _materialize_frames(
    image_or_frames: Any,
    tmp_dir: Path,
) -> Tuple[bool, List[Tuple[str, Optional[Path]]]]:
    """把单帧或帧序列（Path / str / PIL.Image / numpy.ndarray）统一转为路径句柄。"""
    is_single = not isinstance(image_or_frames, (list, tuple))
    items = [image_or_frames] if is_single else list(image_or_frames)
    out: List[Tuple[str, Optional[Path]]] = []
    for idx, item in enumerate(items):
        if isinstance(item, (str, Path)):
            p = Path(item)
            out.append((str(p), p if p.is_file() else None))
            continue
        # 支持 PIL.Image 或 numpy.ndarray 内存帧
        dst = tmp_dir / f"frame_{idx:04d}.png"
        try:
            from PIL import Image

            if isinstance(item, Image.Image):
                item.convert("RGB").save(dst)
                out.append((f"<pil_image:{idx}>", dst))
                continue
            if hasattr(item, "shape") and hasattr(item, "dtype"):
                import numpy as np

                arr = np.asarray(item)
                if arr.ndim == 2:
                    Image.fromarray(arr.astype(np.uint8), mode="L").convert("RGB").save(dst)
                elif arr.ndim == 3:
                    Image.fromarray(arr[:, :, :3].astype(np.uint8), mode="RGB").save(dst)
                else:
                    raise ValueError(f"unsupported array shape: {arr.shape}")
                out.append((f"<ndarray:{idx}>", dst))
                continue
        except Exception:
            pass
        out.append((f"<invalid:{idx}>", None))
    return is_single, out


def _detect_faces_apple(entries: List[Tuple[str, Optional[Path]]]) -> Tuple[bool, List[Dict[str, Any]], str]:
    try:
        import vision_inspector as vi
    except Exception as exc:
        return False, [], f"vision_inspector import failed: {exc}"

    valid_paths = [p for _, p in entries if p is not None]
    if not valid_paths:
        frames = [
            {"source": src, "width": 0, "height": 0, "faces": [], "backend": "apple_vision", "status": "error"}
            for src, _ in entries
        ]
        return False, frames, "no readable image paths"

    try:
        raw_map = vi.inspect_images(valid_paths)
    except Exception as exc:
        return False, [], f"vision_inspector.inspect_images failed: {exc}"

    any_apple = False
    frames: List[Dict[str, Any]] = []
    for src, p in entries:
        if p is None:
            frames.append({
                "source": src,
                "width": 0,
                "height": 0,
                "faces": [],
                "backend": "apple_vision",
                "status": "error",
            })
            continue
        rec = raw_map.get(str(p)) or raw_map.get(str(p.resolve())) or {}
        bname = str(rec.get("backend") or "")
        if bname == "apple_vision":
            any_apple = True
        faces_norm = [
            _normalize_apple_face(f)
            for f in (rec.get("faces") or [])
            if isinstance(f, dict)
        ]
        w = int(rec.get("width") or 0)
        h = int(rec.get("height") or 0)
        st = "ok" if bname == "apple_vision" else ("error" if rec.get("read_error") else "degraded")
        frames.append({
            "source": src,
            "width": w,
            "height": h,
            "faces": faces_norm,
            "backend": bname or "apple_vision",
            "status": st,
        })
    if not any_apple:
        return False, frames, "Apple Vision binary unavailable or fell back to gradient mode"
    return True, frames, ""


def _mediapipe_ear_mar(lms: Any, img_w: int, img_h: int) -> Tuple[Optional[float], Optional[float], Dict[str, Any]]:
    """根据 MediaPipe 468 关键点计算像素纵横比修正后的 eye_open_ratio 与 mouth_open_ratio。"""
    def _pt(idx: int) -> Tuple[float, float]:
        lm = lms[idx]
        return float(lm.x), float(lm.y)

    def _dist_px(a: Tuple[float, float], b: Tuple[float, float]) -> float:
        dx = (a[0] - b[0]) * max(1.0, float(img_w))
        dy = (a[1] - b[1]) * max(1.0, float(img_h))
        return math.hypot(dx, dy)

    try:
        # 左眼 (33, 133 水平角; 159, 145 垂直) 与右眼 (362, 263 水平角; 386, 374 垂直)
        l_w = max(1e-3, _dist_px(_pt(33), _pt(133)))
        l_h = _dist_px(_pt(159), _pt(145))
        r_w = max(1e-3, _dist_px(_pt(362), _pt(263)))
        r_h = _dist_px(_pt(386), _pt(374))
        eye_open = round(((l_h / l_w) + (r_h / r_w)) * 0.5, 4)

        # 内唇 (13 上, 14 下; 78 左嘴角, 308 右嘴角)
        m_w = max(1e-3, _dist_px(_pt(78), _pt(308)))
        m_h = _dist_px(_pt(13), _pt(14))
        mouth_open = round(m_h / m_w, 4)

        le_cx = round((_pt(33)[0] + _pt(133)[0]) * 0.5, 4)
        le_cy = round((_pt(159)[1] + _pt(145)[1]) * 0.5, 4)
        re_cx = round((_pt(362)[0] + _pt(263)[0]) * 0.5, 4)
        re_cy = round((_pt(386)[1] + _pt(374)[1]) * 0.5, 4)
        lm_out = {
            "eye_cx": round((le_cx + re_cx) * 0.5, 4),
            "eye_cy": round((le_cy + re_cy) * 0.5, 4),
            "left_eye": [le_cx, le_cy],
            "right_eye": [re_cx, re_cy],
            "mouth_left": [round(_pt(78)[0], 4), round(_pt(78)[1], 4)],
            "mouth_right": [round(_pt(308)[0], 4), round(_pt(308)[1], 4)],
        }
        return eye_open, mouth_open, lm_out
    except Exception:
        return None, None, {}


def _detect_faces_mediapipe(entries: List[Tuple[str, Optional[Path]]]) -> Tuple[bool, List[Dict[str, Any]], str]:
    try:
        import mediapipe as mp  # type: ignore
        import numpy as np
        from PIL import Image, ImageOps
    except Exception as exc:
        return False, [], f"mediapipe unavailable: {exc}"

    try:
        face_mesh_cls = mp.solutions.face_mesh.FaceMesh
    except Exception as exc:
        return False, [], f"mediapipe FaceMesh unavailable: {exc}"

    frames: List[Dict[str, Any]] = []
    try:
        with face_mesh_cls(
            static_image_mode=True,
            max_num_faces=5,
            refine_landmarks=True,
            min_detection_confidence=0.45,
        ) as mesh:
            for src, p in entries:
                if p is None:
                    frames.append({"source": src, "width": 0, "height": 0, "faces": [], "backend": "mediapipe", "status": "error"})
                    continue
                with Image.open(p) as im:
                    rgb = ImageOps.exif_transpose(im).convert("RGB")
                    w, h = rgb.size
                    arr = np.asarray(rgb)
                res = mesh.process(arr)
                faces_out: List[Dict[str, Any]] = []
                for flm in (getattr(res, "multi_face_landmarks", None) or []):
                    lms = flm.landmark
                    xs = [float(pt.x) for pt in lms]
                    ys = [float(pt.y) for pt in lms]
                    x0, x1 = max(0.0, min(xs)), min(1.0, max(xs))
                    y0, y1 = max(0.0, min(ys)), min(1.0, max(ys))
                    eye_open, mouth_open, lm_dict = _mediapipe_ear_mar(lms, w, h)
                    faces_out.append({
                        "bbox": {"x": round(x0, 4), "y": round(y0, 4), "w": round(max(0.0, x1 - x0), 4), "h": round(max(0.0, y1 - y0), 4)},
                        "landmarks": lm_dict,
                        "eye_cx": lm_dict.get("eye_cx"),
                        "eye_cy": lm_dict.get("eye_cy"),
                        "eye_open_ratio": eye_open,
                        "mouth_open_ratio": mouth_open,
                        "confidence": 1.0,
                    })
                frames.append({"source": src, "width": int(w), "height": int(h), "faces": faces_out, "backend": "mediapipe", "status": "ok"})
    except Exception as exc:
        return False, [], f"mediapipe inference failed: {exc}"
    return True, frames, ""


def _detect_faces_opencv_yunet(entries: List[Tuple[str, Optional[Path]]]) -> Tuple[bool, List[Dict[str, Any]], str]:
    model_path = _find_model_file("SVS_YUNET_MODEL", ("*yunet*.onnx", "face_detection_yunet*.onnx"))
    if model_path is None:
        return False, [], "YuNet ONNX model not found"
    try:
        import cv2  # type: ignore
        import numpy as np
        from PIL import Image, ImageOps
    except Exception as exc:
        return False, [], f"opencv-python unavailable: {exc}"

    if not hasattr(cv2, "FaceDetectorYN"):
        return False, [], "cv2.FaceDetectorYN not available in installed OpenCV"

    frames: List[Dict[str, Any]] = []
    try:
        detector = cv2.FaceDetectorYN.create(str(model_path), "", (320, 320), 0.6, 0.3, 50)
        for src, p in entries:
            if p is None:
                frames.append({"source": src, "width": 0, "height": 0, "faces": [], "backend": "opencv_yunet", "status": "error"})
                continue
            with Image.open(p) as im:
                rgb = ImageOps.exif_transpose(im).convert("RGB")
                w, h = rgb.size
                bgr = np.asarray(rgb)[:, :, ::-1].copy()
            detector.setInputSize((w, h))
            _, raw_faces = detector.detect(bgr)
            faces_out: List[Dict[str, Any]] = []
            if raw_faces is not None:
                for row in raw_faces:
                    x, y, bw, bh = float(row[0]), float(row[1]), float(row[2]), float(row[3])
                    re_x, re_y = float(row[4]) / max(1, w), float(row[5]) / max(1, h)
                    le_x, le_y = float(row[6]) / max(1, w), float(row[7]) / max(1, h)
                    nose_x, nose_y = float(row[8]) / max(1, w), float(row[9]) / max(1, h)
                    rm_x, rm_y = float(row[10]) / max(1, w), float(row[11]) / max(1, h)
                    lm_x, lm_y = float(row[12]) / max(1, w), float(row[13]) / max(1, h)
                    conf = _clamp01(row[14] if len(row) > 14 else 1.0, default=1.0)
                    eye_cx = round((le_x + re_x) * 0.5, 4)
                    eye_cy = round((le_y + re_y) * 0.5, 4)
                    faces_out.append({
                        "bbox": {
                            "x": _clamp01(x / max(1, w)),
                            "y": _clamp01(y / max(1, h)),
                            "w": _clamp01(bw / max(1, w)),
                            "h": _clamp01(bh / max(1, h)),
                        },
                        "landmarks": {
                            "eye_cx": eye_cx,
                            "eye_cy": eye_cy,
                            "left_eye": [round(le_x, 4), round(le_y, 4)],
                            "right_eye": [round(re_x, 4), round(re_y, 4)],
                            "nose": [round(nose_x, 4), round(nose_y, 4)],
                            "mouth_left": [round(lm_x, 4), round(lm_y, 4)],
                            "mouth_right": [round(rm_x, 4), round(rm_y, 4)],
                        },
                        "eye_cx": eye_cx,
                        "eye_cy": eye_cy,
                        "eye_open_ratio": None,
                        "mouth_open_ratio": None,
                        "confidence": conf,
                    })
            frames.append({"source": src, "width": int(w), "height": int(h), "faces": faces_out, "backend": "opencv_yunet", "status": "ok"})
    except Exception as exc:
        return False, [], f"opencv_yunet inference failed: {exc}"
    return True, frames, ""


def detect_faces(
    image_or_frames: Union[str, Path, Any, Sequence[Any]],
    *,
    backend: Optional[str] = None,
) -> Dict[str, Any]:
    """统一跨平台人脸与眼口开合度检测。

    单帧与多帧均返回结构化字典：
    - `ok`, `status`, `backend`, `diagnostic`
    - `frames`: 每帧 `{source, width, height, faces, backend, status}`
    - `faces`: 单帧时等于 `frames[0]["faces"]`；多帧时为附带 `frame_index` 的合并列表
    每条人脸含 `bbox`, `landmarks`, `eye_open_ratio`, `mouth_open_ratio`, `confidence`。
    """
    forced = str(backend or os.environ.get("SVS_VISION_BACKEND") or "").strip().lower()
    with tempfile.TemporaryDirectory(prefix="svs_vb_faces_") as td:
        is_single, entries = _materialize_frames(image_or_frames, Path(td))
        if not entries:
            return {
                "ok": True,
                "status": "ok",
                "backend": "none",
                "diagnostic": "empty input",
                "frames": [],
                "faces": [],
            }
        if not any(p is not None for _, p in entries):
            err_frames = [
                {
                    "source": src,
                    "width": 0,
                    "height": 0,
                    "faces": [],
                    "backend": "none",
                    "status": "error",
                }
                for src, _ in entries
            ]
            return {
                "ok": False,
                "status": "error",
                "backend": "none",
                "diagnostic": "no readable image inputs",
                "frames": err_frames,
                "faces": [],
            }

        order: List[str] = []
        if forced and forced != "auto":
            order = [forced]
        else:
            if platform.system() == "Darwin":
                order.append("apple_vision")
            order.extend(["mediapipe", "opencv_yunet"])

        diags: List[str] = []
        runners = {
            "apple_vision": _detect_faces_apple,
            "mediapipe": _detect_faces_mediapipe,
            "opencv_yunet": _detect_faces_opencv_yunet,
        }
        for name in order:
            fn = runners.get(name)
            if fn is None:
                diags.append(f"unknown backend {name!r}")
                continue
            ok, frames, reason = fn(entries)
            if ok:
                flat_faces: List[Dict[str, Any]] = []
                if is_single:
                    flat_faces = list(frames[0]["faces"]) if frames else []
                else:
                    for fi, fr in enumerate(frames):
                        for f in fr["faces"]:
                            flat_faces.append({**f, "frame_index": fi})
                return {
                    "ok": True,
                    "status": "ok",
                    "backend": name,
                    "diagnostic": "",
                    "frames": frames,
                    "faces": flat_faces,
                }
            if reason:
                diags.append(f"{name}: {reason}")

        fallback_frames: List[Dict[str, Any]] = []
        for src, p in entries:
            w, h = _read_image_size(p) if p is not None else (0, 0)
            fallback_frames.append({
                "source": src,
                "width": w,
                "height": h,
                "faces": [],
                "backend": "unavailable",
                "status": "unavailable",
            })
        return {
            "ok": False,
            "status": "unavailable",
            "backend": "unavailable",
            "diagnostic": "; ".join(diags) or "no face detection backend available",
            "frames": fallback_frames,
            "faces": [],
        }


def _run_ocr_apple(img_path: Path) -> Tuple[bool, Dict[str, Any], str]:
    try:
        import vision_inspector as vi
    except Exception as exc:
        return False, {}, f"vision_inspector import failed: {exc}"
    try:
        raw_map = vi.inspect_images([img_path])
    except Exception as exc:
        return False, {}, f"vision_inspector.inspect_images failed: {exc}"

    rec = raw_map.get(str(img_path)) or raw_map.get(str(img_path.resolve())) or {}
    if rec.get("backend") != "apple_vision":
        return False, {}, f"Apple Vision OCR unavailable (backend={rec.get('backend')!r})"

    texts_out: List[Dict[str, Any]] = []
    for item in (rec.get("texts") or []):
        if not isinstance(item, dict):
            continue
        txt = str(item.get("text") or "").strip()
        if not txt:
            continue
        texts_out.append({
            "text": txt,
            "confidence": _clamp01(item.get("conf", item.get("confidence", 1.0)), default=1.0),
            "bbox": _normalize_bbox(item.get("bbox") if isinstance(item.get("bbox"), dict) else item),
        })
    return True, {
        "ok": True,
        "status": "ok",
        "backend": "apple_vision",
        "diagnostic": "",
        "width": int(rec.get("width") or 0),
        "height": int(rec.get("height") or 0),
        "texts": texts_out,
        "full_text": "\n".join(t["text"] for t in texts_out),
    }, ""


def _run_ocr_rapidocr(img_path: Path) -> Tuple[bool, Dict[str, Any], str]:
    engine_cls = None
    mod_used = ""
    for mod_name in ("rapidocr_onnxruntime", "rapidocr"):
        try:
            mod = __import__(mod_name, fromlist=["RapidOCR"])
            engine_cls = getattr(mod, "RapidOCR", None)
            if engine_cls is not None:
                mod_used = mod_name
                break
        except Exception:
            continue
    if engine_cls is None:
        return False, {}, "rapidocr_onnxruntime not installed"

    w, h = _read_image_size(img_path)
    try:
        engine = engine_cls()
        raw_res = engine(str(img_path))
    except Exception as exc:
        return False, {}, f"{mod_used} inference failed: {exc}"

    if hasattr(raw_res, "boxes") and hasattr(raw_res, "txts"):
        boxes = getattr(raw_res, "boxes", None) or []
        txts = getattr(raw_res, "txts", None) or []
        scores = getattr(raw_res, "scores", None) or [1.0] * len(txts)
        entries = list(zip(boxes, txts, scores))
    else:
        entries = raw_res[0] if isinstance(raw_res, tuple) else raw_res
    texts_out: List[Dict[str, Any]] = []
    for row in (entries or []):
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            continue
        poly = row[0]
        txt = str(row[1] or "").strip()
        conf = _clamp01(row[2] if len(row) > 2 else 1.0, default=1.0)
        if not txt:
            continue
        bbox = {"x": 0.0, "y": 0.0, "w": 0.0, "h": 0.0}
        try:
            xs = [float(pt[0]) for pt in poly]
            ys = [float(pt[1]) for pt in poly]
            if w > 0 and h > 0:
                x0, x1 = min(xs) / w, max(xs) / w
                y0, y1 = min(ys) / h, max(ys) / h
                bbox = {
                    "x": _clamp01(x0),
                    "y": _clamp01(y0),
                    "w": _clamp01(max(0.0, x1 - x0)),
                    "h": _clamp01(max(0.0, y1 - y0)),
                }
        except Exception:
            pass
        texts_out.append({"text": txt, "confidence": conf, "bbox": bbox})

    return True, {
        "ok": True,
        "status": "ok",
        "backend": "rapidocr",
        "diagnostic": "",
        "width": w,
        "height": h,
        "texts": texts_out,
        "full_text": "\n".join(t["text"] for t in texts_out),
    }, ""


def run_ocr(
    image_path: Union[str, Path],
    *,
    backend: Optional[str] = None,
) -> Dict[str, Any]:
    """统一跨平台 OCR（macOS Apple Vision 优先，非 macOS 优先 RapidOCR ONNX）。"""
    p = Path(image_path)
    if not p.is_file():
        return {
            "ok": False,
            "status": "error",
            "backend": "none",
            "diagnostic": f"image not found: {p}",
            "width": 0,
            "height": 0,
            "texts": [],
            "full_text": "",
        }

    forced = str(backend or os.environ.get("SVS_VISION_BACKEND") or "").strip().lower()
    if forced and forced != "auto":
        order = [forced]
    else:
        order = ["apple_vision", "rapidocr"] if platform.system() == "Darwin" else ["rapidocr"]

    runners = {
        "apple_vision": _run_ocr_apple,
        "rapidocr": _run_ocr_rapidocr,
    }
    diags: List[str] = []
    for name in order:
        fn = runners.get(name)
        if fn is None:
            diags.append(f"unknown OCR backend {name!r}")
            continue
        ok, payload, reason = fn(p)
        if ok:
            return payload
        if reason:
            diags.append(f"{name}: {reason}")

    w, h = _read_image_size(p)
    return {
        "ok": False,
        "status": "unavailable",
        "backend": "unavailable",
        "diagnostic": "; ".join(diags) or "no OCR backend available",
        "width": w,
        "height": h,
        "texts": [],
        "full_text": "",
    }


def _mask_foreground_ratio(mask_path: Path) -> Optional[float]:
    try:
        import numpy as np
        from PIL import Image

        with Image.open(mask_path) as im:
            arr = np.asarray(im.convert("L"), dtype=np.float32)
        return round(float(np.mean(arr >= 128.0)), 4)
    except Exception:
        return None


def _segment_portrait_apple(img_path: Path, out_mask_path: Path) -> Tuple[bool, Dict[str, Any], str]:
    try:
        import vision_inspector as vi
    except Exception as exc:
        return False, {}, f"vision_inspector import failed: {exc}"

    out_mask_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        ok = bool(vi.segment_person_mask(img_path, out_mask_path))
    except Exception as exc:
        return False, {}, f"vision_inspector.segment_person_mask failed: {exc}"

    if not ok or not out_mask_path.is_file():
        return False, {}, "Apple Vision person segmentation unavailable or failed"

    return True, {
        "ok": True,
        "status": "ok",
        "backend": "apple_vision",
        "mask_path": str(out_mask_path),
        "foreground_ratio": _mask_foreground_ratio(out_mask_path),
        "diagnostic": "",
    }, ""


def _segment_portrait_modnet(img_path: Path, out_mask_path: Path) -> Tuple[bool, Dict[str, Any], str]:
    model_path = _find_model_file("SVS_MODNET_MODEL", ("*modnet*.onnx", "modnet*.onnx"))
    if model_path is None:
        return False, {}, "MODNet ONNX model not found"
    try:
        import numpy as np
        import onnxruntime as ort  # type: ignore
        from PIL import Image, ImageOps
    except Exception as exc:
        return False, {}, f"onnxruntime unavailable: {exc}"

    try:
        bilinear = getattr(getattr(Image, "Resampling", Image), "BILINEAR")
        with Image.open(img_path) as im:
            rgb = ImageOps.exif_transpose(im).convert("RGB")
            orig_w, orig_h = rgb.size
            ref_size = 512
            im_r = rgb.resize((ref_size, ref_size), bilinear)
            arr = (np.asarray(im_r, dtype=np.float32) - 127.5) / 127.5
            inp = np.transpose(arr, (2, 0, 1))[None, :, :, :]

        sess = ort.InferenceSession(str(model_path), providers=["CPUExecutionProvider"])
        in_name = sess.get_inputs()[0].name
        out = sess.run(None, {in_name: inp})[0]
        matte = np.squeeze(out)
        matte_u8 = np.clip(matte * 255.0, 0.0, 255.0).astype(np.uint8)
        out_mask_path.parent.mkdir(parents=True, exist_ok=True)
        Image.fromarray(matte_u8, mode="L").resize((orig_w, orig_h), bilinear).save(out_mask_path)
    except Exception as exc:
        return False, {}, f"MODNet ONNX inference failed: {exc}"

    return True, {
        "ok": True,
        "status": "ok",
        "backend": "modnet_onnx",
        "mask_path": str(out_mask_path),
        "foreground_ratio": _mask_foreground_ratio(out_mask_path),
        "diagnostic": "",
    }, ""


def _segment_portrait_mediapipe(img_path: Path, out_mask_path: Path) -> Tuple[bool, Dict[str, Any], str]:
    try:
        import mediapipe as mp  # type: ignore
        import numpy as np
        from PIL import Image, ImageOps
    except Exception as exc:
        return False, {}, f"mediapipe unavailable: {exc}"

    try:
        seg_cls = mp.solutions.selfie_segmentation.SelfieSegmentation
    except Exception as exc:
        return False, {}, f"mediapipe SelfieSegmentation unavailable: {exc}"

    try:
        with Image.open(img_path) as im:
            rgb = ImageOps.exif_transpose(im).convert("RGB")
            arr = np.asarray(rgb)
        with seg_cls(model_selection=1) as seg:
            res = seg.process(arr)
        mask = getattr(res, "segmentation_mask", None)
        if mask is None:
            return False, {}, "mediapipe returned empty segmentation_mask"
        mask_u8 = np.clip(np.asarray(mask, dtype=np.float32) * 255.0, 0.0, 255.0).astype(np.uint8)
        out_mask_path.parent.mkdir(parents=True, exist_ok=True)
        Image.fromarray(mask_u8, mode="L").save(out_mask_path)
    except Exception as exc:
        return False, {}, f"mediapipe segmentation failed: {exc}"

    return True, {
        "ok": True,
        "status": "ok",
        "backend": "mediapipe",
        "mask_path": str(out_mask_path),
        "foreground_ratio": _mask_foreground_ratio(out_mask_path),
        "diagnostic": "",
    }, ""


def segment_portrait(
    image_path: Union[str, Path],
    out_mask_path: Union[str, Path],
    *,
    backend: Optional[str] = None,
) -> Dict[str, Any]:
    """统一跨平台人像前景分割，输出单通道灰度蒙版 PNG。"""
    src = Path(image_path)
    dst = Path(out_mask_path)
    if not src.is_file():
        return {
            "ok": False,
            "status": "error",
            "backend": "none",
            "mask_path": None,
            "foreground_ratio": None,
            "diagnostic": f"image not found: {src}",
        }

    forced = str(backend or os.environ.get("SVS_VISION_BACKEND") or "").strip().lower()
    if forced and forced != "auto":
        order = [forced]
    else:
        order = (
            ["apple_vision", "modnet_onnx", "mediapipe"]
            if platform.system() == "Darwin"
            else ["modnet_onnx", "mediapipe"]
        )

    runners = {
        "apple_vision": _segment_portrait_apple,
        "modnet_onnx": _segment_portrait_modnet,
        "mediapipe": _segment_portrait_mediapipe,
    }
    diags: List[str] = []
    for name in order:
        fn = runners.get(name)
        if fn is None:
            diags.append(f"unknown segmentation backend {name!r}")
            continue
        ok, payload, reason = fn(src, dst)
        if ok:
            return payload
        if reason:
            diags.append(f"{name}: {reason}")

    return {
        "ok": False,
        "status": "unavailable",
        "backend": "unavailable",
        "mask_path": None,
        "foreground_ratio": None,
        "diagnostic": "; ".join(diags) or "no portrait segmentation backend available",
    }
