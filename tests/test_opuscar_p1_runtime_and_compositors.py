#!/usr/bin/env python3
"""Opuscar P1 运行时、连续摄影机、12fps 拍二节奏与 6 套 WebGL2 物理材质合成器真机回归测试。"""

from __future__ import annotations

import base64
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "short-video-studio" / "assets"
OPUS_RT = ASSETS / "opuscar_runtime"
CANVAS_RT = ASSETS / "canvas_runtime"

JS_FILES = [
    OPUS_RT / "camera_rig.js",
    OPUS_RT / "cadence.js",
    OPUS_RT / "stage_contract.js",
    OPUS_RT / "compositors" / "registry.js",
    OPUS_RT / "compositors" / "ink_wash_paper.js",
    OPUS_RT / "compositors" / "risograph_print.js",
    OPUS_RT / "compositors" / "blueprint_draft.js",
    OPUS_RT / "compositors" / "archive_lighttable.js",
    OPUS_RT / "compositors" / "watercolor_journal.js",
    OPUS_RT / "compositors" / "crt_phosphor.js",
    CANVAS_RT / "stage_clock.js",
]

COMPOSITOR_IDS = [
    "ink_wash_paper",
    "risograph_print",
    "blueprint_draft",
    "archive_lighttable",
    "watercolor_journal",
    "crt_phosphor",
]

HOME_PREFIX_FORBIDDEN = "/" + "Users/"


def _find_chrome_bin() -> str | None:
    env_p = os.environ.get("SVS_CHROME_PATH", "").strip()
    if env_p and Path(env_p).is_file():
        return env_p
    cands = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
    ]
    for c in cands:
        if Path(c).is_file():
            return c
    return None


def _node_tools_dir() -> Path:
    env_d = os.environ.get("SVS_PLAYWRIGHT_DIR", "").strip()
    if env_d and Path(env_d).is_dir():
        return Path(env_d)
    return Path.home() / ".short-video-studio" / "node_tools"


def _decode_png_b64(b64_str: str) -> Image.Image:
    raw = base64.b64decode(b64_str)
    return Image.open(io.BytesIO(raw)).convert("RGBA")


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    font_cands = [
        ASSETS / "fonts" / "AlimamaShuHeiTi-Bold.otf",
        ASSETS / "fonts" / "SourceHanSerifCN-Bold.otf",
        Path("/System/Library/Fonts/Hiragino Sans GB.ttc"),
        Path("/System/Library/Fonts/STHeiti Medium.ttc"),
        Path("/System/Library/Fonts/Supplemental/Songti.ttc"),
        Path("/System/Library/Fonts/Helvetica.ttc"),
    ]
    for fp in font_cands:
        if fp.is_file():
            try:
                return ImageFont.truetype(str(fp), size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _build_showcase_grid(
    tiles: Dict[str, Image.Image],
    metas: Dict[str, Dict[str, Any]],
    metal_ms: Dict[str, float],
    out_path: Path,
) -> Path:
    """将 6 套 1080x1920 真机 Metal WebGL2 渲染样帧拼合为 3x2 展示图。"""
    cols, rows = 3, 2
    tw, th = 360, 640
    pad = 24
    header_h = 84
    label_h = 56
    total_w = pad + cols * (tw + pad)
    total_h = header_h + pad + rows * (th + label_h + pad)

    sheet = Image.new("RGB", (total_w, total_h), (14, 16, 22))
    draw = ImageDraw.Draw(sheet)
    title_font = _load_font(26)
    sub_font = _load_font(16)
    tag_font = _load_font(15)

    draw.text(
        (pad, 20),
        "Opuscar P1 · Six WebGL2 Physical Material Compositors (Metal GPU 1080x1920)",
        fill=(238, 242, 248),
        font=title_font,
    )
    draw.text(
        (pad, 54),
        "World-anchored substrates · Multi-depth CameraRig · Layered 12fps/30fps Cadence · Native Transitions",
        fill=(148, 163, 184),
        font=sub_font,
    )

    for idx, cid in enumerate(COMPOSITOR_IDS):
        r = idx // cols
        c = idx % cols
        x0 = pad + c * (tw + pad)
        y0 = header_h + pad + r * (th + label_h + pad)
        img = tiles[cid].convert("RGB").resize((tw, th), Image.Resampling.LANCZOS)
        sheet.paste(img, (x0, y0))
        draw.rectangle([x0 - 1, y0 - 1, x0 + tw, y0 + th], outline=(62, 72, 88), width=2)

        meta = metas[cid]
        ms_val = metal_ms.get(cid, 0.0)
        line1 = f"{cid}  ({meta.get('name_cn', '')})"
        line2 = f"tone={meta.get('surface_tone')} · {meta.get('default_cadence_fps')}fps · {ms_val:.2f} ms/f [webgl2]"
        draw.text((x0 + 4, y0 + th + 8), line1, fill=(241, 245, 249), font=sub_font)
        draw.text((x0 + 4, y0 + th + 30), line2, fill=(148, 163, 184), font=tag_font)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, format="PNG")
    return out_path


# 真实演示页面 HTML：挂载全部运行时与 6 套合成器，提供专业媒介示范绘制与自测钩子
HARNESS_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <title>Opuscar P1 WebGL2 Compositors Harness</title>
  <style>
    html, body { margin: 0; padding: 0; background: transparent; overflow: hidden; }
    #stage-wrap { position: relative; width: 1080px; height: 1920px; background: transparent; overflow: hidden; }
    #out-canvas { position: absolute; left: 0; top: 0; width: 1080px; height: 1920px; display: block; }
    #dom-probe {
      position: absolute; left: 0; top: 0; width: 40px; height: 40px;
      transform-origin: 0 0; pointer-events: none; opacity: 0.01;
    }
  </style>
  <script src="/assets/canvas_runtime/stage_clock.js"></script>
  <script src="/assets/opuscar_runtime/camera_rig.js"></script>
  <script src="/assets/opuscar_runtime/cadence.js"></script>
  <script src="/assets/opuscar_runtime/stage_contract.js"></script>
  <script src="/assets/opuscar_runtime/compositors/registry.js"></script>
  <script src="/assets/opuscar_runtime/compositors/ink_wash_paper.js"></script>
  <script src="/assets/opuscar_runtime/compositors/risograph_print.js"></script>
  <script src="/assets/opuscar_runtime/compositors/blueprint_draft.js"></script>
  <script src="/assets/opuscar_runtime/compositors/archive_lighttable.js"></script>
  <script src="/assets/opuscar_runtime/compositors/watercolor_journal.js"></script>
  <script src="/assets/opuscar_runtime/compositors/crt_phosphor.js"></script>
</head>
<body>
  <div id="stage-wrap">
    <canvas id="out-canvas" width="1080" height="1920"></canvas>
    <div id="dom-probe"></div>
  </div>
  <script>
  (function () {
    "use strict";
    const RT = window.OpuscarRuntime;
    const W = 1080;
    const H = 1920;

    function createCamera(staticCam) {
      if (staticCam) {
        return RT.createCameraRig({
          width: W, height: H,
          keys: [[0, [0, 0, 1.0, 0]], [3, [0, 0, 1.0, 0]]],
          breatheAmp: 0,
        });
      }
      return RT.createCameraRig({
        width: W, height: H,
        keys: [
          [0.0, [-90, -40, 0.96, -0.012]],
          [1.0, [  25,  30, 1.06,  0.008]],
          [2.0, [ 130, -25, 1.18, -0.006]],
          [3.0, [  40,  15, 1.04,  0.000]],
        ],
        breatheAmp: 0.004,
        breatheFreq: 0.35,
      });
    }

    function drawSubs(text) {
      const c = document.createElement("canvas");
      c.width = W; c.height = H;
      const g = c.getContext("2d");
      g.fillStyle = "rgba(8, 12, 18, 0.72)";
      g.fillRect(140, 1610, 800, 96);
      g.strokeStyle = "#5ef2a8";
      g.lineWidth = 3;
      g.strokeRect(140, 1610, 800, 96);
      g.fillStyle = "#e8fff3";
      g.font = "bold 42px sans-serif";
      g.textAlign = "center";
      g.textBaseline = "middle";
      g.fillText(text, W * 0.5, 1658);
      return c;
    }

    // 针对 6 套合成器分别绘制体现其独特物理特质的示范场景
    function paintScene(id, comp, t, cam, opts) {
      const L = comp.getLayers();
      L.clear();
      const overlay = Boolean(opts && opts.overlayAlpha);
      const lt = RT.Cadence.layeredTime(t, {
        motionFps: comp.meta.default_cadence_fps,
        camFps: 30,
      });
      const tm = comp.meta.default_cadence_fps <= 15 ? lt.tMotion : lt.tCam;
      const boil = lt.boilIdx;

      if (id === "ink_wash_paper") {
        const gw = L.ctx.wet;
        const gd = L.ctx.dry;
        const gs = L.ctx.seal;

        // 远景山水（depth=0.45 慢视差）
        if (!overlay) {
          gw.save();
          cam.applyCanvas(gw, lt.tCam, 0.45);
          gw.fillStyle = "rgba(25,24,22,0.42)";
          gw.beginPath();
          gw.moveTo(-720, 420);
          gw.bezierCurveTo(-360, -80, -80, 140, 180, -140);
          gw.bezierCurveTo(420, -320, 620, 40, 800, 380);
          gw.lineTo(800, 680);
          gw.lineTo(-720, 680);
          gw.closePath();
          gw.fill();
          gw.restore();
        }

        // 中景主体墨山/圆相（depth=1.0）
        gw.save();
        cam.applyCanvas(gw, lt.tCam, 1.0);
        const arcEnd = -Math.PI * 0.4 + Math.PI * (1.25 + 0.35 * Math.sin(tm * 1.4));
        gw.strokeStyle = "rgba(18,16,14,0.92)";
        gw.lineWidth = 44;
        gw.lineCap = "round";
        gw.beginPath();
        gw.arc(0, -120, 260, -Math.PI * 0.8, arcEnd);
        gw.stroke();

        // 墨点节奏
        gw.fillStyle = "rgba(20,18,16,0.78)";
        for (let i = 0; i < 6; i++) {
          const ang = i * 1.05 + tm * 0.3;
          gw.beginPath();
          gw.arc(Math.cos(ang) * 320, -120 + Math.sin(ang) * 280, 18 + (i % 3) * 11, 0, Math.PI * 2);
          gw.fill();
        }
        gw.restore();

        // 干笔飞白笔触 + 手绘沸腾线条
        gd.save();
        cam.applyCanvas(gd, lt.tCam, 1.0);
        gd.strokeStyle = "rgba(15,14,12,0.90)";
        gd.lineWidth = 10;
        RT.Cadence.wobblePath(gd, [[-340, 280], [-110, 240], [160, 290], [360, 245]], boil, 3.2);
        gd.stroke();
        gd.fillStyle = "rgba(15,14,12,0.95)";
        gd.font = "bold 92px serif";
        gd.textAlign = "center";
        gd.fillText("水墨留白", 0, 420);
        gd.restore();

        // 朱砂方印（前景 depth=1.18）
        gs.save();
        cam.applyCanvas(gs, lt.tCam, 1.18);
        gs.fillStyle = "#b8332a";
        gs.fillRect(210, 280, 126, 126);
        gs.clearRect(224, 294, 98, 98);
        gs.fillStyle = "#b8332a";
        gs.fillRect(232, 302, 82, 82);
        gs.fillStyle = "#f2ece0";
        gs.font = "bold 46px serif";
        gs.textAlign = "center";
        gs.textBaseline = "middle";
        gs.fillText("印", 273, 344);
        gs.restore();
      } else if (id === "risograph_print") {
        const gp = L.ctx.plates;
        const ga = L.ctx.accent;

        // R=蓝版，G=黄版，B=荧光粉版，lighter 实现真实套印叠色
        gp.save();
        cam.applyCanvas(gp, lt.tCam, 1.0);

        // 黄版太阳圆
        gp.fillStyle = "rgb(0, 245, 0)";
        gp.beginPath();
        gp.arc(-40, -240, 240, 0, Math.PI * 2);
        gp.fill();

        // 荧光粉版几何叠印（与黄版叠出暖橙红）
        gp.globalCompositeOperation = "lighter";
        gp.fillStyle = "rgb(0, 0, 235)";
        gp.beginPath();
        gp.arc(130, -140, 210, 0, Math.PI * 2);
        gp.fill();

        // 蓝版海浪与构图块（与粉版叠出靛紫、与黄版叠出森绿）
        gp.fillStyle = "rgb(240, 0, 0)";
        const wavePts = [];
        for (let i = 0; i <= 10; i++) {
          const x = -420 + i * 84;
          const y = 130 + Math.sin(i * 0.9 + tm * 2.1) * 46;
          wavePts.push([x, y]);
        }
        wavePts.push([420, 420], [-420, 420]);
        RT.Cadence.wobblePath(gp, wavePts, boil, 2.4, { close: true, fill: true });
        gp.restore();

        // 常规彩色排版（自动投影到三色孔版）
        ga.save();
        cam.applyCanvas(ga, lt.tCam, 1.12);
        ga.fillStyle = "#182436";
        ga.font = "bold 96px sans-serif";
        ga.textAlign = "center";
        ga.fillText("RISO 12FPS", 0, 560);
        ga.restore();
      } else if (id === "blueprint_draft") {
        const gln = L.ctx.lines;
        const gac = L.ctx.accent;

        gln.save();
        cam.applyCanvas(gln, lt.tCam, 1.0);
        gln.strokeStyle = "#e2f7ff";
        gln.lineWidth = 4;

        // 精密齿轮工程制图
        const cx = 0, cy = -120, rOut = 260, rIn = 185, teeth = 16;
        gln.beginPath();
        for (let i = 0; i < teeth * 2; i++) {
          const ang = (i * Math.PI) / teeth + tm * 0.55;
          const rad = i % 2 === 0 ? rOut : rOut - 34;
          const x = cx + Math.cos(ang) * rad;
          const y = cy + Math.sin(ang) * rad;
          if (i === 0) gln.moveTo(x, y);
          else gln.lineTo(x, y);
        }
        gln.closePath();
        gln.stroke();

        gln.beginPath();
        gln.arc(cx, cy, rIn, 0, Math.PI * 2);
        gln.stroke();
        gln.setLineDash([12, 8]);
        gln.beginPath();
        gln.arc(cx, cy, 325, 0, Math.PI * 2);
        gln.stroke();
        gln.setLineDash([]);

        // 工程尺寸标注引线
        gln.beginPath();
        gln.moveTo(-340, 260); gln.lineTo(340, 260);
        gln.moveTo(-340, 235); gln.lineTo(-340, 285);
        gln.moveTo(340, 235); gln.lineTo(340, 285);
        gln.stroke();

        gln.fillStyle = "#e2f7ff";
        gln.font = "bold 54px monospace";
        gln.textAlign = "center";
        gln.fillText("DIA 520.0 MM", 0, 345);
        gln.restore();

        // 琥珀警示节点与误差标尺
        gac.save();
        cam.applyCanvas(gac, lt.tCam, 1.15);
        gac.strokeStyle = "#ffb84d";
        gac.fillStyle = "#ffb84d";
        gac.lineWidth = 5;
        gac.beginPath();
        gac.arc(210, -290, 28, 0, Math.PI * 2);
        gac.stroke();
        gac.beginPath();
        gac.moveTo(232, -310); gac.lineTo(340, -400); gac.lineTo(430, -400);
        gac.stroke();
        gac.font = "bold 36px monospace";
        gac.fillText("TOL ±0.02", 265, -418);
        gac.restore();
      } else if (id === "archive_lighttable") {
        const gsl = L.ctx.slide;
        const gac = L.ctx.accent;

        gsl.save();
        cam.applyCanvas(gsl, lt.tCam, 1.0);
        // 35mm 反转片实体相框 1
        gsl.save();
        gsl.translate(-40, -180);
        gsl.rotate(-0.045);
        gsl.fillStyle = "#222529";
        gsl.fillRect(-310, -240, 620, 480);
        // 透光胶片窗格
        const grd = gsl.createLinearGradient(-260, -180, 260, 180);
        grd.addColorStop(0, "#355c7d");
        grd.addColorStop(0.55, "#c06c84");
        grd.addColorStop(1, "#f67280");
        gsl.fillStyle = grd;
        gsl.fillRect(-255, -180, 510, 340);
        // 胶片齿孔
        gsl.fillStyle = "#f3efe6";
        for (let k = -240; k <= 240; k += 60) {
          gsl.fillRect(k - 14, -222, 28, 20);
          gsl.fillRect(k - 14, 186, 28, 20);
        }
        gsl.restore();

        // 实体档案卡片 2
        gsl.save();
        gsl.translate(30, 340);
        gsl.rotate(0.025);
        gsl.fillStyle = "#faf6ec";
        gsl.fillRect(-320, -135, 640, 270);
        gsl.strokeStyle = "#3a3834";
        gsl.lineWidth = 4;
        gsl.strokeRect(-320, -135, 640, 270);
        gsl.fillStyle = "#1d1f22";
        gsl.font = "bold 52px serif";
        gsl.fillText("ARCHIVE FILE #04", -270, -35);
        gsl.font = "34px monospace";
        gsl.fillText("KODACHROME 64 · 5200K", -270, 45);
        gsl.restore();
        gsl.restore();

        // 红笔审片圈注
        gac.save();
        cam.applyCanvas(gac, lt.tCam, 1.15);
        gac.strokeStyle = "#c84b31";
        gac.lineWidth = 9;
        gac.beginPath();
        gac.ellipse(110, -210, 145, 88, -0.12, 0, Math.PI * 2);
        gac.stroke();
        gac.fillStyle = "#c84b31";
        gac.font = "bold 46px sans-serif";
        gac.fillText("SELECT A", 150, -320);
        gac.restore();
      } else if (id === "watercolor_journal") {
        const gw = L.ctx.wash;
        const gi = L.ctx.ink;

        // 透明水彩湿画色块（钴蓝、鼠尾草绿、赭石、玫瑰红交叠）
        gw.save();
        cam.applyCanvas(gw, lt.tCam, 1.0);
        const blobs = [
          { x: -120, y: -210, r: 220, col: "rgba(50, 100, 150, 0.86)" },
          { x:  130, y: -140, r: 195, col: "rgba(77, 124, 102, 0.84)" },
          { x:  -20, y:   80, r: 215, col: "rgba(201, 133, 59, 0.82)" },
          { x:  145, y:  210, r: 170, col: "rgba(184, 85, 94, 0.84)" },
        ];
        for (let b = 0; b < blobs.length; b++) {
          const it = blobs[b];
          gw.fillStyle = it.col;
          const pts = [];
          for (let k = 0; k < 14; k++) {
            const ang = (k / 14) * Math.PI * 2;
            const rr = it.r * (0.86 + 0.22 * Math.sin(k * 2.3 + b * 1.7 + tm * 0.9));
            pts.push([it.x + Math.cos(ang) * rr, it.y + Math.sin(ang) * rr]);
          }
          RT.Cadence.wobblePath(gw, pts, boil, 3.0, { close: true, fill: true, seed: b + 1 });
        }
        gw.restore();

        // 针管笔手账线框与批注
        gi.save();
        cam.applyCanvas(gi, lt.tCam, 1.08);
        gi.strokeStyle = "#2a2826";
        gi.lineWidth = 4.5;
        RT.Cadence.wobblePath(gi, [[-340, -480], [340, -480], [340, 480], [-340, 480]], boil, 2.6, { close: true });
        gi.stroke();
        gi.fillStyle = "#2a2826";
        gi.font = "bold 62px serif";
        gi.textAlign = "center";
        gi.fillText("300g Cold Press", 0, 560);
        gi.restore();
      } else if (id === "crt_phosphor") {
        const gs = L.ctx.scene;
        const gg = L.ctx.glow;

        // 示波器主体画面
        gs.save();
        cam.applyCanvas(gs, lt.tCam, 1.0);
        gs.strokeStyle = "rgba(94, 242, 168, 0.25)";
        gs.lineWidth = 2;
        for (let x = -360; x <= 360; x += 90) {
          gs.beginPath(); gs.moveTo(x, -360); gs.lineTo(x, 360); gs.stroke();
        }
        for (let y = -360; y <= 360; y += 90) {
          gs.beginPath(); gs.moveTo(-360, y); gs.lineTo(360, y); gs.stroke();
        }

        // 双色示波波形
        gs.strokeStyle = "#5ef2a8";
        gs.lineWidth = 9;
        gs.beginPath();
        for (let i = 0; i <= 120; i++) {
          const u = i / 120;
          const x = -360 + u * 720;
          const y = Math.sin(u * Math.PI * 6 + tm * 4.0) * 165 * Math.sin(u * Math.PI);
          if (i === 0) gs.moveTo(x, y); else gs.lineTo(x, y);
        }
        gs.stroke();

        gs.strokeStyle = "#ff5c93";
        gs.lineWidth = 7;
        gs.beginPath();
        for (let i = 0; i <= 120; i++) {
          const u = i / 120;
          const x = -360 + u * 720;
          const y = Math.cos(u * Math.PI * 4 - tm * 3.0) * 120;
          if (i === 0) gs.moveTo(x, y); else gs.lineTo(x, y);
        }
        gs.stroke();

        gs.fillStyle = "#ffae42";
        gs.font = "bold 64px monospace";
        gs.textAlign = "center";
        gs.fillText("CH-01 // 48.0kHz", 0, -420);
        gs.restore();

        // 专用高光光源层 glow
        gg.save();
        cam.applyCanvas(gg, lt.tCam, 1.0);
        gg.strokeStyle = "#7affc0";
        gg.lineWidth = 14;
        gg.beginPath();
        for (let i = 0; i <= 120; i++) {
          const u = i / 120;
          const x = -360 + u * 720;
          const y = Math.sin(u * Math.PI * 6 + tm * 4.0) * 165 * Math.sin(u * Math.PI);
          if (i === 0) gg.moveTo(x, y); else gg.lineTo(x, y);
        }
        gg.stroke();
        gg.fillStyle = "#ffb84d";
        gg.font = "bold 64px monospace";
        gg.textAlign = "center";
        gg.fillText("CH-01 // 48.0kHz", 0, -420);
        gg.restore();
      }
    }

    function readCornerAndCenterAlpha(canvas) {
      const tmp = document.createElement("canvas");
      tmp.width = canvas.width;
      tmp.height = canvas.height;
      const g = tmp.getContext("2d", { willReadFrequently: true });
      g.clearRect(0, 0, tmp.width, tmp.height);
      g.drawImage(canvas, 0, 0);
      const data = g.getImageData(0, 0, tmp.width, tmp.height).data;
      const w = tmp.width;
      const h = tmp.height;
      const at = (x, y) => data[(y * w + x) * 4 + 3];
      const corners = [
        at(8, 8),
        at(w - 9, 8),
        at(8, h - 9),
        at(w - 9, h - 9),
      ];
      let maxA = 0;
      let opaquePx = 0;
      // 步长 4 采样全图主体覆盖
      for (let y = 0; y < h; y += 4) {
        for (let x = 0; x < w; x += 4) {
          const a = at(x, y);
          if (a > maxA) maxA = a;
          if (a > 200) opaquePx++;
        }
      }
      return {
        corners: corners,
        maxCornerAlpha: Math.max.apply(null, corners),
        maxAlpha: maxA,
        opaqueSampledPixels: opaquePx,
      };
    }

    function computeCanvasDiff(imgDataA, imgDataB) {
      let sum = 0;
      let changed = 0;
      const n = imgDataA.length / 4;
      for (let i = 0; i < imgDataA.length; i += 4) {
        const d = Math.abs(imgDataA[i] - imgDataB[i])
                + Math.abs(imgDataA[i + 1] - imgDataB[i + 1])
                + Math.abs(imgDataA[i + 2] - imgDataB[i + 2]);
        sum += d / 3;
        if (d > 6) changed++;
      }
      return { meanDiff: sum / Math.max(1, n), changedRatio: changed / Math.max(1, n) };
    }

    function grabRgbaDownsampled(canvas, dw, dh) {
      const tmp = document.createElement("canvas");
      tmp.width = dw; tmp.height = dh;
      const g = tmp.getContext("2d", { willReadFrequently: true });
      g.drawImage(canvas, 0, 0, dw, dh);
      return g.getImageData(0, 0, dw, dh).data;
    }

    function getUnmaskedRenderer(gl) {
      if (!gl) return "";
      const ext = gl.getExtension("WEBGL_debug_renderer_info");
      if (ext) {
        return String(gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) || "");
      }
      return String(gl.getParameter(gl.RENDERER) || "");
    }

    function syncGpu(gl) {
      if (!gl) return;
      const px = new Uint8Array(4);
      gl.readPixels(0, 0, 1, 1, gl.RGBA, gl.UNSIGNED_BYTE, px);
    }

    // 供 Playwright 端调用的测试总入口
    window.__RUN_ALL_METAL_TESTS = function () {
      const ids = RT.Compositors.COMPOSITOR_IDS;
      const metas = {};
      for (const id of ids) {
        metas[id] = RT.Compositors.getCompositorMeta(id);
      }

      // 1) 验证 DOM cssTransform 与 w2s 像素对齐
      const probeCam = createCamera(false);
      const probeEl = document.getElementById("dom-probe");
      const probeT = 1.25;
      const probeDepth = 1.2;
      probeEl.style.transform = probeCam.cssTransform(probeT, probeDepth);
      const rect = probeEl.getBoundingClientRect();
      const stageRect = document.getElementById("stage-wrap").getBoundingClientRect();
      const expected = probeCam.w2s(0, 0, probeT, probeDepth);
      const cssCheck = {
        actualX: rect.left - stageRect.left,
        actualY: rect.top - stageRect.top,
        expectedX: expected.sx,
        expectedY: expected.sy,
        errPx: Math.hypot((rect.left - stageRect.left) - expected.sx, (rect.top - stageRect.top) - expected.sy),
      };

      // 2) 验证 StageContract 契约（DUR / READY / OPUSCAR_META / EV / TEXTS / seek / render）
      const contract = RT.createStageContract({
        dur: 3.0, width: W, height: H, fps: 30,
        compositorId: "ink_wash_paper", surfaceTone: "paper", cadenceFps: 12,
      });
      contract.emitEvent(1.5, "impact", { intensity: 0.9, pan: 0.2, cue: "seal_stamp" });
      contract.emitEvent(0.5, "transition", { intensity: 0.7, pan: -0.1, cue: "ink_bloom" });
      contract.emitEvent(0.5, "transition", { intensity: 0.7, pan: -0.1, cue: "ink_bloom" }); // 去重验证
      contract.addSilence(2.0, 2.6, "title_hold");
      contract.setRenderer(function (t) {
        // 模拟打字机首帧即上报完整 fullText
        contract.registerText("hero_title", "水墨留白与物理纸张", 140, 240, 940, 380);
      });
      window.render(0.5);
      contract.markReady(true);

      const contractSnapshot = {
        dur: window.DUR,
        ready: window.READY,
        meta: window.OPUSCAR_META,
        ev: window.EV,
        textsAtHalf: window.TEXTS(0.5),
        seekEqualsRender: window.seek === window.render,
      };

      // 3) 逐套验证 6 套 WebGL2 合成器
      const results = {};
      for (const id of ids) {
        const cv = document.createElement("canvas");
        cv.width = W; cv.height = H;
        const comp = RT.Compositors.createCompositor(id, cv);
        const initInfo = comp.init();
        const cam = createCamera(false);
        const gl = cv.getContext("webgl2");
        const rendererStr = getUnmaskedRenderer(gl);
        const subs = id === "crt_phosphor" ? drawSubs("CRT 显像管字幕共入管验证") : null;

        // 渲染 t=0.5 与 t=1.5 并测 Metal 真实同步单帧耗时（含 readPixels GPU 栅栏）
        paintScene(id, comp, 0.5, cam, { overlayAlpha: false });
        comp.render(0.5, { camera: cam, overlayAlpha: false, beatKick: 0.0, subsCanvas: subs });
        syncGpu(gl);
        const png05 = cv.toDataURL("image/png").split(",")[1];
        const snap05 = grabRgbaDownsampled(cv, 180, 320);

        const tBenchStart = performance.now();
        const benchIters = 5;
        for (let bi = 0; bi < benchIters; bi++) {
          const bt = 1.1 + bi * 0.1;
          paintScene(id, comp, bt, cam, { overlayAlpha: false });
          comp.render(bt, { camera: cam, overlayAlpha: false, beatKick: bi === 2 ? 0.6 : 0.0, subsCanvas: subs });
          syncGpu(gl);
        }
        const metalMsPerFrame = (performance.now() - tBenchStart) / benchIters;

        paintScene(id, comp, 1.5, cam, { overlayAlpha: false });
        comp.render(1.5, { camera: cam, overlayAlpha: false, beatKick: 0.25, subsCanvas: subs });
        syncGpu(gl);
        const snap15 = grabRgbaDownsampled(cv, 180, 320);
        const diffTime = computeCanvasDiff(snap05, snap15);

        // 验证媒介原生转场
        paintScene(id, comp, 1.5, cam, { overlayAlpha: false });
        comp.render(1.5, {
          camera: cam, overlayAlpha: false,
          transition: { progress: 0.48, type: comp.meta.native_transition },
          subsCanvas: subs,
        });
        syncGpu(gl);
        const snapTrans = grabRgbaDownsampled(cv, 180, 320);
        const diffTrans = computeCanvasDiff(snap15, snapTrans);

        // 验证 12fps 拍二冻结与跨步（对 12fps 材质关闭相机移动）
        let twosCheck = null;
        if (comp.meta.default_cadence_fps === 12) {
          const staticCam = createCamera(true);
          paintScene(id, comp, 0.50, staticCam, { overlayAlpha: false });
          comp.render(0.50, { camera: staticCam, overlayAlpha: false });
          syncGpu(gl);
          const sA = grabRgbaDownsampled(cv, 180, 320);

          paintScene(id, comp, 0.52, staticCam, { overlayAlpha: false });
          comp.render(0.52, { camera: staticCam, overlayAlpha: false });
          syncGpu(gl);
          const sB = grabRgbaDownsampled(cv, 180, 320);

          paintScene(id, comp, 0.60, staticCam, { overlayAlpha: false });
          comp.render(0.60, { camera: staticCam, overlayAlpha: false });
          syncGpu(gl);
          const sC = grabRgbaDownsampled(cv, 180, 320);

          twosCheck = {
            sameSlotMeanDiff: computeCanvasDiff(sA, sB).meanDiff,
            nextSlotMeanDiff: computeCanvasDiff(sA, sC).meanDiff,
          };
        }

        // 验证透明叠层模式 (overlayAlpha = true)
        const staticCamOv = createCamera(true);
        paintScene(id, comp, 0.5, staticCamOv, { overlayAlpha: true });
        comp.render(0.5, { camera: staticCamOv, overlayAlpha: true, subsCanvas: null });
        syncGpu(gl);
        const overlayStats = readCornerAndCenterAlpha(cv);

        // 验证 CRT 字幕入管确实改变像素
        let subsDiff = null;
        if (id === "crt_phosphor") {
          paintScene(id, comp, 1.5, cam, { overlayAlpha: false });
          comp.render(1.5, { camera: cam, overlayAlpha: false, beatKick: 0.25, subsCanvas: null });
          syncGpu(gl);
          const snapNoSubs = grabRgbaDownsampled(cv, 180, 320);
          subsDiff = computeCanvasDiff(snap15, snapNoSubs).meanDiff;
        }

        const glErr = gl ? gl.getError() : 0;
        comp.dispose();

        // 验证 Canvas2D 降级通道
        const cv2d = document.createElement("canvas");
        cv2d.width = 270; cv2d.height = 480;
        const comp2d = RT.Compositors.createCompositor(id, cv2d, { forceBackend: "canvas2d" });
        const init2d = comp2d.init();
        const cam2d = RT.createCameraRig({ width: 270, height: 480, keys: [[0, [0, 0, 0.25, 0]]], breatheAmp: 0 });
        paintScene(id, comp2d, 0.5, cam2d, { overlayAlpha: false });
        comp2d.render(0.5, { camera: cam2d, overlayAlpha: false });
        const d2d = cv2d.getContext("2d", { willReadFrequently: true }).getImageData(0, 0, 270, 480).data;
        let nonZero2d = 0;
        for (let k = 0; k < d2d.length; k += 16) {
          if (d2d[k] + d2d[k + 1] + d2d[k + 2] > 0) nonZero2d++;
        }
        comp2d.dispose();

        results[id] = {
          backend: initInfo.backend,
          renderer: rendererStr,
          glErr: glErr,
          metalMsPerFrame: Number(metalMsPerFrame.toFixed(2)),
          diffTime: diffTime,
          diffTrans: diffTrans,
          twosCheck: twosCheck,
          overlayStats: overlayStats,
          subsDiff: subsDiff,
          fallbackBackend: init2d.backend,
          fallbackNonZeroSamples: nonZero2d,
          png05Base64: png05,
        };
      }

      return {
        ids: ids,
        metas: metas,
        cssCheck: cssCheck,
        contractSnapshot: contractSnapshot,
        results: results,
      };
    };

    window.__RUN_SWIFTSHADER_BENCH = function (targetIds) {
      const out = {};
      for (const id of targetIds) {
        const cv = document.createElement("canvas");
        cv.width = W; cv.height = H;
        const comp = RT.Compositors.createCompositor(id, cv);
        const initInfo = comp.init();
        const gl = cv.getContext("webgl2");
        const cam = createCamera(false);
        const rendererStr = getUnmaskedRenderer(gl);

        // warmup 1 帧（带 readPixels 同步栅栏强制真实光栅化）
        paintScene(id, comp, 0.25, cam, { overlayAlpha: false });
        comp.render(0.25, { camera: cam, overlayAlpha: false });
        syncGpu(gl);

        // 连续测 3 帧完整渲染（绘制+纹理上传+片元光栅+readPixels 同步）
        const iters = 3;
        const t0 = performance.now();
        for (let i = 0; i < iters; i++) {
          const tt = 0.5 + i * 0.25;
          paintScene(id, comp, tt, cam, { overlayAlpha: false });
          comp.render(tt, { camera: cam, overlayAlpha: false, beatKick: i === 1 ? 0.5 : 0.0 });
          syncGpu(gl);
        }
        const totalMs = performance.now() - t0;

        // 单独测纯合成器片元渲染耗时（不含 2D 层重绘，含 readPixels 同步）
        paintScene(id, comp, 1.0, cam, { overlayAlpha: false });
        const t1 = performance.now();
        for (let i = 0; i < iters; i++) {
          comp.render(1.0 + i * 0.1, { camera: cam, overlayAlpha: false });
          syncGpu(gl);
        }
        const compOnlyMs = (performance.now() - t1) / iters;

        const sample = grabRgbaDownsampled(cv, 64, 64);
        let lumaSum = 0;
        for (let i = 0; i < sample.length; i += 4) {
          lumaSum += 0.299 * sample[i] + 0.587 * sample[i + 1] + 0.114 * sample[i + 2];
        }
        const meanLuma = lumaSum / (sample.length / 4);
        comp.dispose();

        out[id] = {
          backend: initInfo.backend,
          renderer: rendererStr,
          totalMsPerFrame: Number((totalMs / iters).toFixed(2)),
          compositorOnlyMsPerFrame: Number(compOnlyMs.toFixed(2)),
          meanLuma: Number(meanLuma.toFixed(2)),
        };
      }
      return out;
    };
  })();
  </script>
</body>
</html>
"""


# Node Playwright 驱动脚本（通过 stdin 传入 JSON 配置，stdout 返回结构化 JSON 结果）
PLAYWRIGHT_DRIVER_MJS = r"""
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { createRequire } from "node:module";
import { pathToFileURL } from "node:url";

const cfg = JSON.parse(fs.readFileSync(0, "utf-8"));

async function loadPlaywright(toolsDir) {
  const pkgJson = path.join(toolsDir, "package.json");
  const req = createRequire(fs.existsSync(pkgJson) ? pkgJson : path.join(toolsDir, "node_modules", "_anchor.js"));
  for (const name of ["playwright-core", "playwright"]) {
    try {
      const resolved = req.resolve(name);
      const mod = await import(pathToFileURL(resolved).href);
      return mod.default || mod;
    } catch {}
  }
  throw new Error("Playwright not found in " + toolsDir);
}

const MIME = {
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json; charset=utf-8",
};

function startServer(workDir, assetsDir) {
  const srv = http.createServer((req, res) => {
    const u = decodeURIComponent((req.url || "/").split("?")[0]);
    if (u === "/favicon.ico") {
      res.writeHead(204);
      res.end();
      return;
    }
    let target = null;
    if (u === "/" || u === "/harness.html") {
      target = path.join(workDir, "harness.html");
    } else if (u.startsWith("/assets/")) {
      const rel = u.slice("/assets/".length);
      const cand = path.resolve(assetsDir, rel);
      if (cand.startsWith(path.resolve(assetsDir) + path.sep) && fs.existsSync(cand)) {
        target = cand;
      }
    }
    if (!target || !fs.existsSync(target)) {
      res.writeHead(404);
      res.end("Not Found");
      return;
    }
    res.writeHead(200, { "Content-Type": MIME[path.extname(target)] || "application/octet-stream" });
    fs.createReadStream(target).pipe(res);
  });
  return new Promise((resolve) => srv.listen(0, "127.0.0.1", () => resolve({ srv, port: srv.address().port })));
}

const pw = await loadPlaywright(cfg.toolsDir);
const { srv, port } = await startServer(cfg.workDir, cfg.assetsDir);
const errors = [];

let browser = null;
try {
  browser = await pw.chromium.launch({
    headless: true,
    executablePath: cfg.chromeBin || undefined,
    args: cfg.chromeArgs,
  });
  const ctx = await browser.newContext({ viewport: { width: 1080, height: 1920 }, deviceScaleFactor: 1 });
  const page = await ctx.newPage();
  page.on("pageerror", (e) => errors.push("pageerror: " + String(e)));
  page.on("console", (m) => {
    if (m.type() === "error") errors.push("console.error: " + m.text());
  });
  await page.goto(`http://127.0.0.1:${port}/harness.html`, { waitUntil: "load", timeout: 60000 });

  let payload = null;
  if (cfg.mode === "metal_all") {
    payload = await page.evaluate(() => window.__RUN_ALL_METAL_TESTS());
  } else if (cfg.mode === "swiftshader_bench") {
    payload = await page.evaluate((ids) => window.__RUN_SWIFTSHADER_BENCH(ids), cfg.benchIds);
  }
  await ctx.close();
  process.stdout.write(JSON.stringify({ ok: errors.length === 0, errors, payload }));
} finally {
  if (browser) await browser.close().catch(() => {});
  srv.close();
}
"""


class OpuscarP1RuntimeAndCompositorsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="svs_opuscar_p1_")
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_01_js_syntax_and_clean_room_redlines(self) -> None:
        self.assertTrue(shutil.which("node"), "需要安装 node 以校验 JS 语法")
        for fp in JS_FILES:
            self.assertTrue(fp.is_file(), f"缺少文件: {fp}")
            res = subprocess.run(["node", "--check", str(fp)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"{fp.name} 语法报错: {res.stderr}")
            text = fp.read_text(encoding="utf-8")
            self.assertNotIn(HOME_PREFIX_FORBIDDEN, text, f"{fp.name} 禁止包含本机家目录绝对路径")
            self.assertNotIn("Lemo" + "Lab", text, f"{fp.name} 禁止包含上游落款")
            self.assertNotIn("Opus " + "5.5", text, f"{fp.name} 禁止包含上游落款")

        self_txt = Path(__file__).resolve().read_text(encoding="utf-8")
        self.assertNotIn(HOME_PREFIX_FORBIDDEN, self_txt, "测试文件自身禁止包含个人家目录绝对路径")

    def test_02_math_camera_cadence_contract_and_stage_clock_compat(self) -> None:
        script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

const assetsDir = process.argv[1];

function makeSandbox() {
  const sb = {
    Math, Number, Array, Object, String, Boolean, Float64Array, Float32Array, Uint8Array,
    Map, Set, Date, Promise, Error, TypeError, RangeError, JSON,
    isFinite, isNaN, parseInt, parseFloat, console,
    navigator: { webdriver: true },
    location: { search: "?render=1" },
  };
  sb.window = sb;
  sb.globalThis = sb;
  sb.self = sb;
  return vm.createContext(sb);
}

// A) 独立加载 stage_clock.js 验证 100% 向下兼容 + 内置轻回退函数
const sbStageOnly = makeSandbox();
vm.runInContext(fs.readFileSync(path.join(assetsDir, "canvas_runtime/stage_clock.js"), "utf-8"), sbStageOnly);
const S0 = sbStageOnly.SVSStage;
assert.equal(typeof S0.clamp, "function");
assert.equal(typeof S0.lerp, "function");
assert.equal(typeof S0.kf, "function");
assert.equal(typeof S0.kfZoom, "function");
assert.equal(typeof S0.spring, "function");
assert.equal(typeof S0.noise2, "function");
assert.equal(typeof S0.fbm, "function");
assert.equal(typeof S0.mixLinearColor, "function");
assert.equal(typeof S0.monotone, "function");
assert.equal(typeof S0.track, "function");
assert.equal(typeof S0.stepOnTwos, "function");
assert.equal(typeof S0.createCameraRig, "function");
assert.equal(S0.stepOnTwos(0.51, 12), S0.stepOnTwos(0.55, 12));

// B) 加载完整 OpuscarRuntime + stage_clock 代理验证
const sb = makeSandbox();
for (const rel of [
  "opuscar_runtime/camera_rig.js",
  "opuscar_runtime/cadence.js",
  "opuscar_runtime/stage_contract.js",
  "opuscar_runtime/compositors/registry.js",
  "canvas_runtime/stage_clock.js",
]) {
  vm.runInContext(fs.readFileSync(path.join(assetsDir, rel), "utf-8"), sb);
}

const RT = sb.OpuscarRuntime;
const S = sb.SVSStage;

// 1. Fritsch-Carlson 保单调样条：陡阶跃输入绝不过冲
const stepSpline = RT.monotone([[0, 0], [1, 0], [1.2, 100], [2.5, 100], [3.0, 40]]);
for (let t = 0; t <= 1.0; t += 0.05) {
  assert.ok(Math.abs(stepSpline(t)) < 1e-9, "平台段应严格静止: " + stepSpline(t));
}
let prev = 0;
for (let t = 1.0; t <= 1.2; t += 0.01) {
  const v = stepSpline(t);
  assert.ok(v >= prev - 1e-9 && v <= 100 + 1e-9, "递增段严禁过冲: " + v);
  prev = v;
}
for (let t = 1.2; t <= 2.5; t += 0.05) {
  assert.ok(Math.abs(stepSpline(t) - 100) < 1e-9, "高位平台段严禁过冲: " + stepSpline(t));
}

// 2. 多维 track
const tr = RT.track([[0, [0, 10, 1]], [2, [200, -30, 2]]]);
const mid = tr(1);
assert.equal(mid.length, 3);
assert.ok(mid[0] > 0 && mid[0] < 200);
assert.ok(mid[1] < 10 && mid[1] > -30);

// 3. CameraRig 乱序 seek 确定性、多景深视差、往返投影与纸面世界坐标
const cam = RT.createCameraRig({
  width: 1080, height: 1920,
  keys: [[0, [0, 0, 1.0, 0]], [2, [240, -120, 1.4, 0.12]]],
  breatheAmp: 0.004, breatheFreq: 0.35,
});
const stA = cam.stateAt(1.1);
cam.stateAt(2.8);
cam.stateAt(0.1);
const stB = cam.stateAt(1.1);
assert.deepEqual(stA, stB, "乱序 seek 必须严格确定");

const pFar = cam.w2s(0, 0, 1.5, 0.4);
const pMid = cam.w2s(0, 0, 1.5, 1.0);
const pNear = cam.w2s(0, 0, 1.5, 1.5);
const dFar = Math.hypot(pFar.sx - 540, pFar.sy - 960);
const dMid = Math.hypot(pMid.sx - 540, pMid.sy - 960);
const dNear = Math.hypot(pNear.sx - 540, pNear.sy - 960);
assert.ok(dFar < dMid && dMid < dNear, "远/中/近景深视差位移须严格递增");

const back = cam.s2w(pMid.sx, pMid.sy, 1.5, 1.0);
assert.ok(Math.hypot(back.wx, back.wy) < 1e-6, "w2s <-> s2w 往返须精确可逆");

const pc0 = cam.paperCoords(0, 0.5);
const pc2 = cam.paperCoords(2, 0.5);
assert.ok(Math.hypot(pc2[0] - pc0[0], pc2[1] - pc0[1]) > 50, "纸面世界坐标须随摄影机移动");

// 4. Cadence 分层帧率与工具集
assert.equal(RT.Cadence.stepOnTwos(-0.5, 12), 0);
const lt1 = RT.Cadence.layeredTime(0.50, { motionFps: 12, camFps: 30 });
const lt2 = RT.Cadence.layeredTime(0.52, { motionFps: 12, camFps: 30 });
const lt3 = RT.Cadence.layeredTime(0.60, { motionFps: 12, camFps: 30 });
assert.equal(lt1.tCam, 0.50);
assert.equal(lt2.tCam, 0.52);
assert.equal(lt1.tMotion, lt2.tMotion);
assert.equal(lt1.boilIdx, lt2.boilIdx);
assert.notEqual(lt1.boilIdx, lt3.boilIdx);

const r1 = RT.Cadence.mulberry32(42);
const r2 = RT.Cadence.mulberry32(42);
assert.deepEqual([r1(), r1(), r1()], [r2(), r2(), r2()]);
assert.ok(RT.Cadence.hash1(12.34) >= 0 && RT.Cadence.hash1(12.34) < 1);
assert.ok(RT.Cadence.vnoise(3.5) >= 0 && RT.Cadence.vnoise(3.5) <= 1);
assert.equal(RT.Cadence.springSettle(0.5, 1.0), 0);
assert.ok(Math.abs(RT.Cadence.springSettle(10, 0) - 1) < 1e-3);
assert.equal(RT.Cadence.overshootBack(0), 0);
assert.equal(RT.Cadence.overshootBack(1), 1);
assert.ok(RT.Cadence.overshootBack(0.75) > 1.0);
assert.equal(RT.Cadence.env(0.0, 0.2, 2.0), 0);
assert.equal(RT.Cadence.env(1.0, 0.2, 2.0), 1);

const w0 = RT.Cadence.wobblePath(null, [[0, 0], [100, 0], [100, 100]], 3, 2.0);
const w0Dup = RT.Cadence.wobblePath(null, [[0, 0], [100, 0], [100, 100]], 3, 2.0);
const w1 = RT.Cadence.wobblePath(null, [[0, 0], [100, 0], [100, 100]], 4, 2.0);
assert.deepEqual(w0, w0Dup);
assert.notDeepEqual(w0, w1);

// 5. StageContract 事件去重排序、silence、打字机 fullText 及 seek/render 同步
const sc = RT.createStageContract({
  dur: 5.0, width: 1080, height: 1920,
  compositorId: "risograph_print", surfaceTone: "paper", cadenceFps: 12,
});
sc.emitEvent(2.0, "stamp", { intensity: 0.8, pan: 0.3 });
sc.emitEvent(0.4, "sweep", { intensity: 0.6, pan: -0.2 });
sc.emitEvent(0.4, "sweep", { intensity: 0.6, pan: -0.2 }); // 重复去重
sc.addSilence(3.0, 3.8, "breath");
assert.equal(sb.EV.length, 3);
assert.deepEqual(sb.EV.map((e) => e.t), [0.4, 2.0, 3.0]);
assert.equal(sb.EV[2].type, "silence");
assert.equal(sb.EV[2].t1, 3.8);
sc.setRenderer((t) => {
  sc.registerText("t1", "完整字幕打字机首帧上报", 100, 200, 980, 320, { pass: false });
});
sb.seek(0.04);
assert.equal(sb.TEXTS(0.04)[0].text, "完整字幕打字机首帧上报");
assert.equal(sb.seek, sb.render);
assert.equal(S.stepOnTwos(0.51, 12), RT.Cadence.stepOnTwos(0.51, 12));

// 6. Compositors 元信息注册表完整性
assert.deepEqual(Array.from(RT.Compositors.COMPOSITOR_IDS), [
  "ink_wash_paper", "risograph_print", "blueprint_draft",
  "archive_lighttable", "watercolor_journal", "crt_phosphor",
]);
for (const cid of RT.Compositors.COMPOSITOR_IDS) {
  const m = RT.Compositors.getCompositorMeta(cid);
  for (const field of ["id", "name_cn", "surface_tone", "default_cadence_fps", "sound_family", "palette", "native_transition"]) {
    assert.ok(m && m[field] !== undefined, cid + " missing " + field);
  }
}
console.log("NODE_MATH_CONTRACT_OK");
"""
        res = subprocess.run(
            ["node", "-e", script, str(ASSETS)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(res.returncode, 0, f"Node 运行时单测失败:\nSTDOUT={res.stdout}\nSTDERR={res.stderr}")
        self.assertIn("NODE_MATH_CONTRACT_OK", res.stdout)

    def _run_playwright_driver(self, mode: str, chrome_args: List[str], bench_ids: List[str] | None = None) -> Dict[str, Any]:
        chrome_bin = _find_chrome_bin()
        self.assertIsNotNone(chrome_bin, "未找到本机 Google Chrome / Chromium 可执行文件")
        tools_dir = _node_tools_dir()
        self.assertTrue((tools_dir / "node_modules").is_dir(), f"未找到 Playwright 工具目录: {tools_dir}")

        (self.tmp_dir / "harness.html").write_text(HARNESS_HTML, encoding="utf-8")
        driver_path = self.tmp_dir / "driver.mjs"
        driver_path.write_text(PLAYWRIGHT_DRIVER_MJS, encoding="utf-8")

        cfg = {
            "mode": mode,
            "workDir": str(self.tmp_dir),
            "assetsDir": str(ASSETS),
            "toolsDir": str(tools_dir),
            "chromeBin": chrome_bin,
            "chromeArgs": chrome_args,
            "benchIds": bench_ids or [],
        }
        proc = subprocess.run(
            ["node", str(driver_path)],
            input=json.dumps(cfg),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(proc.returncode, 0, f"Playwright 驱动执行失败 ({mode}):\nSTDERR={proc.stderr}")
        out = json.loads(proc.stdout)
        self.assertTrue(out.get("ok"), f"浏览器控制台/页面报错 ({mode}): {out.get('errors')}")
        return out["payload"]

    def test_03_metal_webgl2_six_compositors_and_overlay_alpha(self) -> None:
        metal_args = [
            "--use-angle=metal",
            "--enable-gpu",
            "--ignore-gpu-blocklist",
            "--force-color-profile=srgb",
            "--disable-dev-shm-usage",
        ]
        payload = self._run_playwright_driver("metal_all", metal_args)

        # 1) 验证 DOM cssTransform 与 w2s 像素对齐
        css_check = payload["cssCheck"]
        self.assertLess(
            css_check["errPx"],
            0.5,
            f"cssTransform 与 w2s 像素偏差过大: {css_check}",
        )

        # 2) 验证 StageContract 契约
        snap = payload["contractSnapshot"]
        self.assertAlmostEqual(snap["dur"], 3.0, places=3)
        self.assertTrue(snap["ready"])
        self.assertTrue(snap["seekEqualsRender"])
        self.assertEqual(snap["meta"]["compositorId"], "ink_wash_paper")
        self.assertEqual(len(snap["ev"]), 3, f"事件应按 t 去重稳定排序: {snap['ev']}")
        self.assertEqual([e["t"] for e in snap["ev"]], [0.5, 1.5, 2.0])
        self.assertEqual(snap["ev"][2]["type"], "silence")
        self.assertEqual(snap["ev"][2]["t1"], 2.6)
        self.assertEqual(snap["textsAtHalf"][0]["text"], "水墨留白与物理纸张")

        # 3) 校验 6 套 WebGL2 合成器真机输出
        results = payload["results"]
        metas = payload["metas"]
        tiles: Dict[str, Image.Image] = {}
        metal_ms: Dict[str, float] = {}

        for cid in COMPOSITOR_IDS:
            r = results[cid]
            self.assertEqual(r["backend"], "webgl2", f"{cid} 未启用 WebGL2 硬件渲染: {r}")
            self.assertEqual(r["glErr"], 0, f"{cid} 存在 WebGL 错误码: {r['glErr']}")
            self.assertGreater(
                r["diffTime"]["meanDiff"],
                1.5,
                f"{cid} t=0.5 与 t=1.5 像素差异过小（摄影机/动画未生效）: {r['diffTime']}",
            )
            self.assertGreater(
                r["diffTrans"]["meanDiff"],
                1.0,
                f"{cid} 原生媒介转场未产生显著视觉变化: {r['diffTrans']}",
            )

            # 12fps 拍二风格验证：同槽位静止、跨槽位更新
            if metas[cid]["default_cadence_fps"] == 12:
                tc = r["twosCheck"]
                self.assertIsNotNone(tc)
                self.assertEqual(tc["sameSlotMeanDiff"], 0.0, f"{cid} 12fps 同槽位应完全静止: {tc}")
                self.assertGreater(tc["nextSlotMeanDiff"], 0.05, f"{cid} 12fps 跨槽位应触发拍二更新: {tc}")

            # 透明叠层模式：四角严格 Alpha=0，主体清晰显影 Alpha>200
            ov = r["overlayStats"]
            self.assertEqual(
                ov["maxCornerAlpha"],
                0,
                f"{cid} overlayAlpha=true 四角背景须完全透明 Alpha=0，实测: {ov}",
            )
            self.assertGreater(
                ov["maxAlpha"],
                200,
                f"{cid} overlayAlpha=true 主体区域应有不透明像素 Alpha>200，实测: {ov}",
            )
            self.assertGreater(
                ov["opaqueSampledPixels"],
                100,
                f"{cid} overlayAlpha=true 主体显影面积不足: {ov}",
            )

            # CRT 字幕共入管校验
            if cid == "crt_phosphor":
                self.assertGreater(r["subsDiff"], 0.5, "crt_phosphor 字幕未能正确合成入管")

            # Canvas2D 降级通道校验
            self.assertEqual(r["fallbackBackend"], "canvas2d")
            self.assertGreater(r["fallbackNonZeroSamples"], 50)

            # 解码 PNG 验证图像尺寸与非空
            img = _decode_png_b64(r["png05Base64"])
            self.assertEqual(img.size, (1080, 1920))
            arr = np.asarray(img.convert("RGB"), dtype=np.float32)
            self.assertGreater(float(arr.std()), 6.0, f"{cid} 渲染画面过于单调或空白")
            tiles[cid] = img
            metal_ms[cid] = float(r["metalMsPerFrame"])

        # 生成 3x2 拼图
        out_env = os.environ.get("OPUSCAR_SHOWCASE_OUT", "").strip()
        showcase_path = Path(out_env) if out_env else (self.tmp_dir / "six_compositors_metal_3x2.png")
        _build_showcase_grid(tiles, metas, metal_ms, showcase_path)
        self.assertTrue(showcase_path.is_file() and showcase_path.stat().st_size > 20000)

        print("\n[Metal GPU WebGL2 1080x1920 Benchmark]")
        for cid in COMPOSITOR_IDS:
            print(
                f"  - {cid:20s}: {metal_ms[cid]:6.2f} ms/f "
                f"(backend={results[cid]['backend']}, renderer={results[cid]['renderer']})"
            )

    def test_04_swiftshader_1080x1920_benchmark(self) -> None:
        swift_args = [
            "--use-gl=angle",
            "--use-angle=swiftshader",
            "--enable-unsafe-swiftshader",
            "--force-color-profile=srgb",
            "--disable-dev-shm-usage",
        ]
        bench_ids = ["ink_wash_paper", "risograph_print"]
        res = self._run_playwright_driver("swiftshader_bench", swift_args, bench_ids=bench_ids)

        print("\n[SwiftShader WebGL2 1080x1920 Benchmark]")
        for cid in bench_ids:
            item = res[cid]
            self.assertEqual(item["backend"], "webgl2", f"SwiftShader 下 {cid} 应成功启动 WebGL2: {item}")
            if item.get("renderer") and item["renderer"].lower() != "webkit webgl":
                self.assertIn("swiftshader", item["renderer"].lower(), f"预期命中 SwiftShader 渲染器: {item}")
            self.assertGreater(item["totalMsPerFrame"], 0.0)
            self.assertGreater(item["meanLuma"], 40.0, f"SwiftShader 下 {cid} 纸面画面不应全黑: {item}")
            print(
                f"  - {cid:20s}: total={item['totalMsPerFrame']:7.2f} ms/f | "
                f"compositor_only={item['compositorOnlyMsPerFrame']:7.2f} ms/f | "
                f"renderer={item['renderer']}"
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
