/* compositors/blueprint_draft.js — 深普鲁士工程蓝晒物理合成器 (WebGL2 + Canvas2D 降级)
 * 物理特性：世界锚定普鲁士氰版晒印纸底与精密工程测量网格、化学晒印微斑与纸齿边缘、
 * 氰白描线 UV 曝光柔光显影、琥珀警示标注层、标尺光带扫过转场、支持全屏与透明叠层双模式。
 */
(function (root, factory) {
  const api = factory(root);
  if (typeof module === "object" && module && module.exports) {
    module.exports = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : window, function (root) {
  "use strict";

  const NS = (root.OpuscarRuntime = root.OpuscarRuntime || {});

  const META = {
    id: "blueprint_draft",
    name_cn: "工程蓝晒",
    surface_tone: "dark",
    default_cadence_fps: 30,
    sound_family: "blueprint_draft",
    native_transition: "ruler_scan",
    palette: {
      paper: "#0d2647",
      paperDeep: "#07172d",
      cyanLine: "#dff6ff",
      grid: "#295a94",
      accent: "#ffb84d",
    },
  };

  const BLUEPRINT_FS = `#version 300 es
precision highp float;

uniform sampler2D uLines;
uniform sampler2D uAccent;
uniform sampler2D uSubs;
uniform vec2 uRes;
uniform vec3 uPaper;      // (ox, oy, zoom) 世界锚定
uniform vec3 uPaperCol;
uniform vec3 uDeepCol;
uniform vec3 uLineCol;
uniform vec3 uGridCol;
uniform float uTime;
uniform float uBeatKick;
uniform float uOverlay;
uniform float uHasSubs;
uniform vec2 uTrans;      // (progress 0..1, active)

out vec4 o;

float hash21(vec2 p) {
  p = fract(p * vec2(233.34, 851.73));
  p += dot(p, p + 23.45);
  return fract(p.x * p.y);
}

float vnoise(vec2 p) {
  vec2 i = floor(p);
  vec2 f = fract(p);
  vec2 u = f * f * (3.0 - 2.0 * f);
  return mix(
    mix(hash21(i), hash21(i + vec2(1.0, 0.0)), u.x),
    mix(hash21(i + vec2(0.0, 1.0)), hash21(i + vec2(1.0, 1.0)), u.x),
    u.y
  );
}

float fbm(vec2 p) {
  float a = 0.0, w = 0.5;
  for (int i = 0; i < 4; i++) {
    a += w * vnoise(p);
    p = p * 2.02 + vec2(13.7, 27.1);
    w *= 0.5;
  }
  return a;
}

float gridLine(vec2 p, float stepPx, float widthPx) {
  vec2 g = abs(fract(p / stepPx - 0.5) - 0.5) * stepPx;
  float d = min(g.x, g.y);
  return 1.0 - smoothstep(widthPx * 0.5, widthPx * 0.5 + 1.0, d);
}

float crossHair(vec2 p, float stepPx) {
  vec2 cell = abs(fract(p / stepPx - 0.5) - 0.5) * stepPx;
  float hArm = (1.0 - smoothstep(0.5, 1.3, cell.y)) * (1.0 - smoothstep(5.5, 7.0, cell.x));
  float vArm = (1.0 - smoothstep(0.5, 1.3, cell.x)) * (1.0 - smoothstep(5.5, 7.0, cell.y));
  return clamp(max(hArm, vArm), 0.0, 1.0);
}

void main() {
  vec2 fc = vec2(gl_FragCoord.x, uRes.y - gl_FragCoord.y);
  vec2 wp = (fc - uRes * 0.5) / max(0.15, uPaper.z) + uPaper.xy;
  vec2 uv = fc / uRes;
  vec2 px = 1.0 / uRes;

  // 1) 氰白描线与 8 邻域紫外曝光微晕 + 纸齿边缘调制
  vec4 lineC = texture(uLines, uv);
  float glowSum = 0.0;
  glowSum += texture(uLines, uv + px * vec2( 2.0,  0.0)).a;
  glowSum += texture(uLines, uv + px * vec2(-2.0,  0.0)).a;
  glowSum += texture(uLines, uv + px * vec2( 0.0,  2.0)).a;
  glowSum += texture(uLines, uv + px * vec2( 0.0, -2.0)).a;
  glowSum += texture(uLines, uv + px * vec2( 1.5,  1.5)).a * 0.7;
  glowSum += texture(uLines, uv + px * vec2(-1.5,  1.5)).a * 0.7;
  glowSum += texture(uLines, uv + px * vec2( 1.5, -1.5)).a * 0.7;
  glowSum += texture(uLines, uv + px * vec2(-1.5, -1.5)).a * 0.7;
  float exposureHalo = clamp(glowSum / 6.8, 0.0, 1.0);

  // 纸齿轻微啃蚀，赋予晒印纸感
  float tooth = 0.84 + 0.16 * vnoise(wp * 0.65);
  float lineAlpha = clamp(lineC.a * tooth, 0.0, 1.0);
  vec3 lineRgb = mix(uLineCol, lineC.rgb, 0.55) * (0.94 + 0.08 * vnoise(wp * 0.35));

  vec4 accC = texture(uAccent, uv);
  float accA = clamp(accC.a * (0.88 + 0.12 * vnoise(wp * 0.72 + 4.1)), 0.0, 1.0);

  // 2) 标尺光带扫过转场（ruler_scan）
  float scanReveal = 1.0;
  float scanBand = 0.0;
  float scanTicks = 0.0;
  if (uTrans.y > 0.5) {
    float scanY = mix(-40.0, uRes.y + 40.0, uTrans.x);
    scanReveal = 1.0 - smoothstep(-8.0, 8.0, fc.y - scanY);
    float dy = abs(fc.y - scanY);
    scanBand = exp(-pow(dy / 22.0, 2.0)) * 0.85 + exp(-pow(dy / 3.0, 2.0)) * 0.95;
    float tick = 1.0 - smoothstep(0.6, 1.4, abs(fract(fc.x / 20.0 - 0.5) - 0.5) * 20.0);
    scanTicks = tick * exp(-pow(dy / 10.0, 2.0)) * 0.65;
  }

  lineAlpha *= scanReveal;
  exposureHalo *= scanReveal;
  accA *= scanReveal;

  vec4 subSample = uHasSubs > 0.5 ? texture(uSubs, uv) : vec4(0.0);

  if (uOverlay > 0.5) {
    // 透明叠层模式：背景严格透明，仅显影氰白工程线、UV微晕、标尺扫描光与警示标注
    float haloA = exposureHalo * 0.36 * (1.0 - lineAlpha);
    float bandA = clamp(scanBand * 0.55 + scanTicks * 0.45, 0.0, 0.85);
    float totalA = clamp(1.0 - (1.0 - lineAlpha) * (1.0 - haloA) * (1.0 - accA) * (1.0 - bandA), 0.0, 1.0);
    vec3 outRgb = mix(vec3(0.45, 0.82, 1.0), lineRgb, clamp(lineAlpha / max(lineAlpha + haloA, 1e-4), 0.0, 1.0));
    if (accA > 1e-3) {
      outRgb = mix(outRgb, accC.rgb, accA / max(totalA, 1e-4));
    }
    if (bandA > 1e-3) {
      outRgb = mix(outRgb, vec3(0.76, 0.96, 1.0), bandA * 0.65);
    }
    if (subSample.a > 1e-3) {
      outRgb = mix(outRgb, subSample.rgb, subSample.a);
      totalA = max(totalA, subSample.a);
    }
    if (totalA < 0.005) {
      o = vec4(0.0);
    } else {
      o = vec4(clamp(outRgb, 0.0, 1.0) * totalA, totalA);
    }
    return;
  }

  // 全屏成片模式：深普鲁士晒印化学云斑 + 纸纹 + 世界锚定精密测量双网格
  float chemLo = fbm(wp * 0.0024) - 0.5;
  float chemHi = fbm(wp * 0.0095 + vec2(6.3, 2.9)) - 0.5;
  float grain = vnoise(wp * 0.82) - 0.5;
  float stain = smoothstep(0.58, 0.86, fbm(wp * 0.0062 + vec2(17.0, 9.0)));

  vec2 ndc = uv - 0.5;
  float radial = dot(ndc, ndc);
  vec3 bg = mix(uPaperCol, uDeepCol, clamp(radial * 1.45, 0.0, 1.0));
  bg *= 1.0 + chemLo * 0.24 + chemHi * 0.11 + grain * 0.052;
  bg += vec3(0.028, 0.062, 0.095) * stain; // 自然手工铁氰化钾晒印云雾微斑

  // 世界锚定测量网格（次网格 24px、主网格 120px、十字准星）
  float fineFade = smoothstep(0.45, 0.95, uPaper.z);
  float subGrid = gridLine(wp, 24.0, 0.9) * 0.22 * fineFade;
  float majGrid = gridLine(wp, 120.0, 1.35) * 0.44;
  float xHair = crossHair(wp, 120.0) * 0.58;
  float gridMix = clamp(subGrid + majGrid + xHair, 0.0, 0.85);
  bg = mix(bg, uGridCol * 1.25, gridMix * (1.0 + uBeatKick * 0.35));

  // 合成紫外晒印微晕 + 氰白描线 + 琥珀标注 + 标尺扫描光带
  vec3 col = bg;
  col += vec3(0.28, 0.65, 0.88) * exposureHalo * (0.34 + uBeatKick * 0.25);
  col = mix(col, lineRgb, lineAlpha);
  col = mix(col, accC.rgb, accA);
  col += vec3(0.58, 0.90, 1.0) * (scanBand * 0.55 + scanTicks * 0.50);

  if (subSample.a > 1e-3) {
    col = mix(col, subSample.rgb, subSample.a);
  }

  // 纸张边缘轻微晒印暗边
  float edgeVig = smoothstep(0.32, 0.78, length(ndc));
  col *= 1.0 - edgeVig * 0.22;

  o = vec4(clamp(col, 0.0, 1.0), 1.0);
}`;

  function createBlueprintCompositor(canvas, opts, meta) {
    const util = NS.Compositors._util;
    const cfg = opts || {};
    const W = Math.max(2, Math.round(canvas.width || cfg.width || 1080));
    const H = Math.max(2, Math.round(canvas.height || cfg.height || 1920));
    if (canvas.width !== W) canvas.width = W;
    if (canvas.height !== H) canvas.height = H;

    const layers = util.buildLayerBundle(W, H, ["lines", "accent"], "lines", "accent");
    const paperCol = util.hexToRgb01(cfg.paperColor || meta.palette.paper);
    const deepCol = util.hexToRgb01(cfg.deepColor || meta.palette.paperDeep);
    const lineCol = util.hexToRgb01(cfg.lineColor || meta.palette.cyanLine);
    const gridCol = util.hexToRgb01(cfg.gridColor || meta.palette.grid);

    let initialized = false;
    let gl = null;
    let ctx2d = null;
    let prog = null;
    let tri = null;
    let texLines = null;
    let texAccent = null;
    let texSubs = null;
    let U = {};

    const inst = {
      id: meta.id,
      meta: meta,
      backend: "uninitialized",
      init: init,
      getLayers: function () {
        return layers;
      },
      render: render,
      resize: resize,
      dispose: dispose,
    };

    function init() {
      if (initialized) return { backend: inst.backend, width: canvas.width, height: canvas.height };
      gl = util.acquireWebGL2(canvas, cfg);
      if (gl) {
        try {
          prog = util.compileProgram(gl, util.FULLSCREEN_VS, BLUEPRINT_FS);
          tri = util.createFullscreenTriangle(gl);
          texLines = util.createTexture2D(gl, 0, 0, true);
          texAccent = util.createTexture2D(gl, 0, 0, true);
          texSubs = util.createTexture2D(gl, 0, 0, true);
          const names = [
            "uLines", "uAccent", "uSubs", "uRes", "uPaper", "uPaperCol",
            "uDeepCol", "uLineCol", "uGridCol", "uTime", "uBeatKick",
            "uOverlay", "uHasSubs", "uTrans",
          ];
          for (let i = 0; i < names.length; i++) {
            U[names[i]] = gl.getUniformLocation(prog, names[i]);
          }
          inst.backend = "webgl2";
          initialized = true;
          return { backend: inst.backend, width: canvas.width, height: canvas.height };
        } catch (_) {
          gl = null;
        }
      }
      ctx2d = canvas.getContext("2d");
      inst.backend = "canvas2d";
      initialized = true;
      return { backend: inst.backend, width: canvas.width, height: canvas.height };
    }

    function resize(nw, nh) {
      const rw = Math.max(2, Math.round(nw));
      const rh = Math.max(2, Math.round(nh));
      canvas.width = rw;
      canvas.height = rh;
      layers.resize(rw, rh);
    }

    function renderCanvas2D(t, params) {
      const w = canvas.width;
      const h = canvas.height;
      const overlayAlpha = Boolean(params.overlayAlpha);
      const pCoords = util.resolvePaperCoords(params.camera, t, 0.5);
      const trans = util.resolveTransition(params.transition, w, h, meta.native_transition);

      ctx2d.save();
      ctx2d.setTransform(1, 0, 0, 1, 0, 0);
      ctx2d.clearRect(0, 0, w, h);

      if (!overlayAlpha) {
        ctx2d.fillStyle = meta.palette.paper;
        ctx2d.fillRect(0, 0, w, h);
        const step = 120 * pCoords[2];
        const ox = ((-pCoords[0] * pCoords[2]) % step + step) % step;
        const oy = ((-pCoords[1] * pCoords[2]) % step + step) % step;
        ctx2d.strokeStyle = "rgba(41,90,148,0.45)";
        ctx2d.lineWidth = 1;
        ctx2d.beginPath();
        for (let x = ox; x < w; x += step) {
          ctx2d.moveTo(x, 0);
          ctx2d.lineTo(x, h);
        }
        for (let y = oy; y < h; y += step) {
          ctx2d.moveTo(0, y);
          ctx2d.lineTo(w, y);
        }
        ctx2d.stroke();
      }

      ctx2d.drawImage(layers.lines, 0, 0);
      ctx2d.drawImage(layers.accent, 0, 0);
      if (trans.active) {
        const sy = trans.progress * h;
        ctx2d.fillStyle = "rgba(180,242,255,0.45)";
        ctx2d.fillRect(0, sy - 4, w, 8);
      }
      if (params.subsCanvas) {
        ctx2d.drawImage(params.subsCanvas, 0, 0, w, h);
      }
      ctx2d.restore();
    }

    function render(t, params) {
      if (!initialized) init();
      const optsRun = params || {};
      const w = canvas.width;
      const h = canvas.height;
      const tt = Math.max(0, Number(t) || 0);

      if (inst.backend !== "webgl2" || !gl || gl.isContextLost()) {
        if (!ctx2d) {
          ctx2d = canvas.getContext("2d");
          inst.backend = "canvas2d";
        }
        renderCanvas2D(tt, optsRun);
        return;
      }

      const overlayAlpha = Boolean(optsRun.overlayAlpha);
      const pCoords = util.resolvePaperCoords(optsRun.camera, tt, 0.5);
      const trans = util.resolveTransition(optsRun.transition, w, h, meta.native_transition);
      const beatKick = util.clamp(Number(optsRun.beatKick) || 0, 0, 1.5);

      gl.bindFramebuffer(gl.FRAMEBUFFER, null);
      gl.viewport(0, 0, w, h);
      gl.disable(gl.BLEND);
      gl.clearColor(0, 0, 0, overlayAlpha ? 0 : 1);
      gl.clear(gl.COLOR_BUFFER_BIT);

      gl.useProgram(prog);
      util.uploadCanvasTexture(gl, 0, texLines, layers.lines, false);
      util.uploadCanvasTexture(gl, 1, texAccent, layers.accent, false);
      if (optsRun.subsCanvas) {
        util.uploadCanvasTexture(gl, 2, texSubs, optsRun.subsCanvas, false);
      }

      gl.uniform1i(U.uLines, 0);
      gl.uniform1i(U.uAccent, 1);
      gl.uniform1i(U.uSubs, 2);
      gl.uniform2f(U.uRes, w, h);
      gl.uniform3f(U.uPaper, pCoords[0], pCoords[1], pCoords[2]);
      gl.uniform3f(U.uPaperCol, paperCol[0], paperCol[1], paperCol[2]);
      gl.uniform3f(U.uDeepCol, deepCol[0], deepCol[1], deepCol[2]);
      gl.uniform3f(U.uLineCol, lineCol[0], lineCol[1], lineCol[2]);
      gl.uniform3f(U.uGridCol, gridCol[0], gridCol[1], gridCol[2]);
      gl.uniform1f(U.uTime, tt);
      gl.uniform1f(U.uBeatKick, beatKick);
      gl.uniform1f(U.uOverlay, overlayAlpha ? 1.0 : 0.0);
      gl.uniform1f(U.uHasSubs, optsRun.subsCanvas ? 1.0 : 0.0);
      gl.uniform2f(U.uTrans, trans.progress, trans.active ? 1.0 : 0.0);

      gl.bindVertexArray(tri.vao);
      gl.drawArrays(gl.TRIANGLES, 0, 3);
      gl.bindVertexArray(null);
    }

    function dispose() {
      if (gl) {
        if (texLines) gl.deleteTexture(texLines);
        if (texAccent) gl.deleteTexture(texAccent);
        if (texSubs) gl.deleteTexture(texSubs);
        if (tri) {
          gl.deleteBuffer(tri.buf);
          gl.deleteVertexArray(tri.vao);
        }
        if (prog) gl.deleteProgram(prog);
      }
      initialized = false;
    }

    return inst;
  }

  if (NS.Compositors && typeof NS.Compositors.registerCompositor === "function") {
    NS.Compositors.registerCompositor(META, createBlueprintCompositor);
  } else {
    NS._compositorPending = NS._compositorPending || [];
    NS._compositorPending.push({ meta: META, factory: createBlueprintCompositor });
  }

  return { meta: META, create: createBlueprintCompositor };
});
