/* compositors/risograph_print.js — 孔版三色套印物理合成器 (WebGL2 + Canvas2D 降级)
 * 物理特性：RGB 三版分色套印独立错位 uOff[3] + 独立半调网屏角（15°/0°/75°）+ 12fps 油墨针孔与走纸沸腾
 * + 暖米原纸减色乘法叠印 + 滚筒扫墨 uSweep 转场 + 节拍错版弹跳 beatKick + 透明叠层模式。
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
    id: "risograph_print",
    name_cn: "孔版套印",
    surface_tone: "paper",
    default_cadence_fps: 12,
    sound_family: "riso_print",
    native_transition: "drum_sweep",
    palette: {
      paper: "#f6f1e6",
      blue: "#0078bf",
      yellow: "#ffe800",
      pink: "#ff48b0",
      inkDark: "#1d2738",
    },
  };

  const RISO_FS = `#version 300 es
precision highp float;

uniform sampler2D uPlates; // R=蓝版密度, G=黄版密度, B=荧光粉版密度
uniform sampler2D uAccent; // 常规彩色层自动分色叠印
uniform sampler2D uSubs;
uniform vec2 uRes;
uniform vec3 uPaperCoord;
uniform vec3 uPaperCol;
uniform vec3 uInk[3];
uniform vec2 uOff[3];      // 三版独立错位（含节拍弹跳）
uniform float uRot[3];     // 三版独立微旋转
uniform float uAng[3];     // 三版半调网屏角（15°/0°/75°）
uniform float uSweep[3];   // 三版滚筒扫墨前沿 x (px)
uniform float uSeed;       // 12fps 走纸油墨沸腾种子
uniform float uPeriod;     // 半调点阵周期 px
uniform float uGrain;
uniform float uOverlay;
uniform float uHasSubs;

out vec4 o;

float h21(vec2 p) {
  vec3 p3 = fract(vec3(p.xyx) * 0.1031);
  p3 += dot(p3, p3.yzx + 33.33);
  return fract((p3.x + p3.y) * p3.z);
}

float h21s(vec2 p, float s) {
  return h21(p + s * 17.13);
}

float vn(vec2 p, float s) {
  vec2 i = floor(p);
  vec2 f = fract(p);
  vec2 u = f * f * (3.0 - 2.0 * f);
  return mix(
    mix(h21s(i, s), h21s(i + vec2(1.0, 0.0), s), u.x),
    mix(h21s(i + vec2(0.0, 1.0), s), h21s(i + vec2(1.0, 1.0), s), u.x),
    u.y
  );
}

vec2 rot2(vec2 v, float a) {
  float c = cos(a);
  float s = sin(a);
  return vec2(c * v.x - s * v.y, s * v.x + c * v.y);
}

// 将常规彩色 accent 图层按减色油墨吸收投影到 3 版密度
vec3 rgbToRisoPlates(vec4 c) {
  if (c.a <= 0.002) return vec3(0.0);
  // 偏青蓝落蓝版，偏黄暖落黄版，偏品红落荧光粉版，深黑同时落三版
  float bPlate = clamp((1.0 - c.r) * 0.92 + (1.0 - max(c.r, max(c.g, c.b))) * 0.35, 0.0, 1.0) * c.a;
  float yPlate = clamp((1.0 - c.b) * 0.92 + (1.0 - max(c.r, max(c.g, c.b))) * 0.25, 0.0, 1.0) * c.a;
  float pPlate = clamp((1.0 - c.g) * 0.92 + (1.0 - max(c.r, max(c.g, c.b))) * 0.30, 0.0, 1.0) * c.a;
  return vec3(bPlate, yPlate, pPlate);
}

float samplePlateDensity(int idx, vec2 q) {
  if (q.x < 0.0 || q.y < 0.0 || q.x > uRes.x || q.y > uRes.y) return 0.0;
  vec2 uv = q / uRes;
  vec4 pRaw = texture(uPlates, uv);
  float dMain = pRaw[idx] * pRaw.a;
  vec4 aRaw = texture(uAccent, uv);
  vec3 aPlates = rgbToRisoPlates(aRaw);
  return clamp(1.0 - (1.0 - dMain) * (1.0 - aPlates[idx]), 0.0, 1.0);
}

void main() {
  vec2 fc = vec2(gl_FragCoord.x, uRes.y - gl_FragCoord.y);
  vec2 wp = (fc - uRes * 0.5) / max(0.15, uPaperCoord.z) + uPaperCoord.xy;

  // 暖米孔版原纸（世界坐标锚定：走纸方向纤维 + 温和纸斑）
  float fib = vn(wp * vec2(0.85, 0.22), 7.0) * 0.55 + vn(wp * 0.045, 9.0) * 0.45;
  vec3 paperCol = uPaperCol * (0.972 + 0.036 * fib);

  vec3 multCol = vec3(1.0);
  float unionCover = 0.0;

  for (int i = 0; i < 3; i++) {
    float fi = float(i);
    vec2 q = rot2(fc - uRes * 0.5, uRot[i]) + uRes * 0.5 - uOff[i];
    float d = samplePlateDensity(i, q);

    // 滚筒扫墨转场：左侧已印区 + 前沿滚筒加浓墨带
    float reveal = 1.0 - smoothstep(-6.0, 6.0, fc.x - uSweep[i]);
    float rollerBand = exp(-pow((fc.x - uSweep[i]) / 24.0, 2.0)) * step(uSweep[i], uRes.x + 80.0);
    if (d < 0.003 && rollerBand < 0.02) continue;

    // 独立网屏角半调网点（跟随本版错位走）
    vec2 g = rot2(q, uAng[i]) / uPeriod;
    float spot = 1.0 - (cos(6.2831853 * g.x) + cos(6.2831853 * g.y) + 2.0) * 0.25;

    // 12fps 沸腾油墨颗粒 + 静态版面粗边
    float nStatic = h21s(floor(q * 0.85), 3.1 + fi * 4.3);
    float nBoil = h21s(floor(q * 0.85), uSeed + fi * 5.7);
    float nGrain = mix(nStatic, nBoil, 0.42);
    float nEdge = vn(q * 0.32, 1.7 + fi * 2.1);

    float thr = spot + (nGrain - 0.5) * 0.17 * uGrain + (nEdge - 0.5) * 0.11;
    float cov = smoothstep(thr - 0.075, thr + 0.075, d * 1.08);
    cov = max(cov, smoothstep(0.88, 1.0, d) * 0.96);

    // 实心色块中的 12fps 油墨白针孔（纸底透出）
    float pinRand = h21s(floor(q * 0.55), uSeed * 0.7 + fi * 9.3);
    cov *= 1.0 - step(0.952 - 0.032 * uGrain, pinRand) * 0.72 * smoothstep(0.35, 1.0, d);

    // 沿走纸方向的油墨条纹与墨量起伏
    float streak = vn(vec2(q.x * 0.024, q.y * 0.0024), 11.0 + fi);
    float blot = vn(q * 0.0042, 5.0 + fi * 2.3);
    float inkEven = clamp(0.81 + 0.13 * streak + 0.08 * blot, 0.0, 1.0);

    float c = clamp(cov * inkEven * reveal + rollerBand * 0.42 * smoothstep(0.0, 0.25, d), 0.0, 1.0);
    multCol *= mix(vec3(1.0), uInk[i], c);
    unionCover = 1.0 - (1.0 - unionCover) * (1.0 - c);
  }

  vec4 subSample = uHasSubs > 0.5 ? texture(uSubs, fc / uRes) : vec4(0.0);

  if (uOverlay > 0.5) {
    // 透明叠层模式：背景透明 Alpha=0，仅显影三色油墨套印体
    float a = clamp(unionCover, 0.0, 1.0);
    vec3 rgb = multCol;
    if (subSample.a > 1e-3) {
      rgb = mix(rgb, subSample.rgb, subSample.a);
      a = max(a, subSample.a);
    }
    if (a < 0.005) {
      o = vec4(0.0);
    } else {
      o = vec4(clamp(rgb, 0.0, 1.0) * a, a);
    }
    return;
  }

  vec3 col = paperCol * multCol;
  if (subSample.a > 1e-3) {
    col = mix(col, subSample.rgb, subSample.a);
  }
  o = vec4(clamp(col, 0.0, 1.0), 1.0);
}`;

  function createRisographCompositor(canvas, opts, meta) {
    const util = NS.Compositors._util;
    const cfg = opts || {};
    const W = Math.max(2, Math.round(canvas.width || cfg.width || 1080));
    const H = Math.max(2, Math.round(canvas.height || cfg.height || 1920));
    if (canvas.width !== W) canvas.width = W;
    if (canvas.height !== H) canvas.height = H;

    const layers = util.buildLayerBundle(W, H, ["plates", "accent"], "plates", "accent");
    const paperCol = util.hexToRgb01(cfg.paperColor || meta.palette.paper);
    const inkCols = [
      util.hexToRgb01(cfg.blueInk || meta.palette.blue),
      util.hexToRgb01(cfg.yellowInk || meta.palette.yellow),
      util.hexToRgb01(cfg.pinkInk || meta.palette.pink),
    ];

    let initialized = false;
    let gl = null;
    let ctx2d = null;
    let prog = null;
    let tri = null;
    let texPlates = null;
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
          prog = util.compileProgram(gl, util.FULLSCREEN_VS, RISO_FS);
          tri = util.createFullscreenTriangle(gl);
          texPlates = util.createTexture2D(gl, 0, 0, true);
          texAccent = util.createTexture2D(gl, 0, 0, true);
          texSubs = util.createTexture2D(gl, 0, 0, true);
          const names = [
            "uPlates", "uAccent", "uSubs", "uRes", "uPaperCoord", "uPaperCol",
            "uInk", "uOff", "uRot", "uAng", "uSweep", "uSeed", "uPeriod",
            "uGrain", "uOverlay", "uHasSubs",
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
      const kick = util.clamp(Number(params.beatKick) || 0, 0, 1.5);
      const trans = util.resolveTransition(params.transition, w, h, meta.native_transition);

      ctx2d.save();
      ctx2d.setTransform(1, 0, 0, 1, 0, 0);
      ctx2d.clearRect(0, 0, w, h);
      if (!overlayAlpha) {
        ctx2d.fillStyle = meta.palette.paper;
        ctx2d.fillRect(0, 0, w, h);
      }
      const off = 2.5 + kick * 8.0;
      ctx2d.globalCompositeOperation = overlayAlpha ? "source-over" : "multiply";
      ctx2d.drawImage(layers.plates, -off, off * 0.6);
      ctx2d.drawImage(layers.accent, off * 0.8, -off * 0.5);
      ctx2d.globalCompositeOperation = "source-over";
      if (trans.active) {
        const sx = trans.progress * w;
        ctx2d.fillStyle = "rgba(0,120,191,0.22)";
        ctx2d.fillRect(sx - 12, 0, 24, h);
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
      const boil = Math.floor(tt * (cfg.cadenceFps || meta.default_cadence_fps) + 1e-6);
      const beatKick = util.clamp(Number(optsRun.beatKick) || 0, 0, 1.5);

      // 确定性 12fps 套印错位微抖 + 节拍错版弹跳
      const j0 = Math.sin(boil * 1.7 + 0.3) * 0.9;
      const j1 = Math.cos(boil * 2.3 + 1.1) * 0.9;
      const j2 = Math.sin(boil * 2.9 + 2.4) * 0.9;
      const kickAmp = 1.0 + beatKick * 4.2;

      const offsets = optsRun.plateOffsets || [
        (-2.6 + j0) * kickAmp, (1.5 - j1) * kickAmp,
        (2.4 + j1) * kickAmp, (-1.8 + j2) * kickAmp,
        (-1.4 - j2) * kickAmp, (-2.3 + j0) * kickAmp,
      ];
      const rots = optsRun.plateRots || [
        -0.0014 * kickAmp,
        0.0011 * kickAmp,
        0.0018 * kickAmp,
      ];

      // 滚筒三版交错扫墨转场
      let sweeps = [w + 200, w + 200, w + 200];
      if (trans.active) {
        const p = trans.progress;
        const p0 = util.clamp(p * 1.25, 0, 1);
        const p1 = util.clamp((p - 0.10) * 1.25, 0, 1);
        const p2 = util.clamp((p - 0.20) * 1.25, 0, 1);
        sweeps = [
          -30 + p0 * (w + 60),
          -30 + p1 * (w + 60),
          -30 + p2 * (w + 60),
        ];
      }

      gl.bindFramebuffer(gl.FRAMEBUFFER, null);
      gl.viewport(0, 0, w, h);
      gl.disable(gl.BLEND);
      gl.clearColor(0, 0, 0, overlayAlpha ? 0 : 1);
      gl.clear(gl.COLOR_BUFFER_BIT);

      gl.useProgram(prog);
      util.uploadCanvasTexture(gl, 0, texPlates, layers.plates, false);
      util.uploadCanvasTexture(gl, 1, texAccent, layers.accent, false);
      if (optsRun.subsCanvas) {
        util.uploadCanvasTexture(gl, 2, texSubs, optsRun.subsCanvas, false);
      }

      gl.uniform1i(U.uPlates, 0);
      gl.uniform1i(U.uAccent, 1);
      gl.uniform1i(U.uSubs, 2);
      gl.uniform2f(U.uRes, w, h);
      gl.uniform3f(U.uPaperCoord, pCoords[0], pCoords[1], pCoords[2]);
      gl.uniform3f(U.uPaperCol, paperCol[0], paperCol[1], paperCol[2]);
      gl.uniform3fv(U.uInk, new Float32Array(inkCols.flat()));
      gl.uniform2fv(U.uOff, new Float32Array(offsets));
      gl.uniform1fv(U.uRot, new Float32Array(rots));
      gl.uniform1fv(U.uAng, new Float32Array([0.261799, 0.0, 1.308997])); // 15° / 0° / 75°
      gl.uniform1fv(U.uSweep, new Float32Array(sweeps));
      gl.uniform1f(U.uSeed, boil);
      gl.uniform1f(U.uPeriod, Number(optsRun.period || cfg.period || 7.2));
      gl.uniform1f(U.uGrain, Number(optsRun.grain !== undefined ? optsRun.grain : 1.0));
      gl.uniform1f(U.uOverlay, overlayAlpha ? 1.0 : 0.0);
      gl.uniform1f(U.uHasSubs, optsRun.subsCanvas ? 1.0 : 0.0);

      gl.bindVertexArray(tri.vao);
      gl.drawArrays(gl.TRIANGLES, 0, 3);
      gl.bindVertexArray(null);
    }

    function dispose() {
      if (gl) {
        if (texPlates) gl.deleteTexture(texPlates);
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
    NS.Compositors.registerCompositor(META, createRisographCompositor);
  } else {
    NS._compositorPending = NS._compositorPending || [];
    NS._compositorPending.push({ meta: META, factory: createRisographCompositor });
  }

  return { meta: META, create: createRisographCompositor };
});
