/* compositors/crt_phosphor.js — 显像管荧光磷屏多 Pass 物理合成器 (WebGL2 + Canvas2D 降级)
 * 物理管线：4 级可分离高斯金字塔 Bloom + 橙红玻璃内反射光晕（halation）+ YCbCr 水平色度带宽受限与红偏
 * + 字幕共入管显影 + 3px 亮度自适应动态扫描线 + RGB 垂直荧光栅 + 显像管开关机/磁带寻迹转场 + 透明叠层模式。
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
    id: "crt_phosphor",
    name_cn: "显像管磷屏",
    surface_tone: "dark",
    default_cadence_fps: 30,
    sound_family: "crt_phosphor",
    native_transition: "crt_power",
    palette: {
      screen: "#0b0e14",
      phosphorGreen: "#5ef2a8",
      phosphorAmber: "#ffae42",
      cyan: "#55d6ff",
      magenta: "#ff5c93",
    },
  };

  // Pass 1：提取主画面高光 + 专用光源层 glow，下采样至 1/2
  const PRE_FS = `#version 300 es
precision highp float;
in vec2 vUv;
out vec4 o;
uniform sampler2D uScene;
uniform sampler2D uGlow;
uniform vec2 uPx;
uniform float uThr;
uniform float uSceneGain;

vec3 tapLight(vec2 q) {
  vec4 s = texture(uScene, q);
  vec3 sr = s.rgb * s.a;
  float luma = dot(sr, vec3(0.299, 0.587, 0.114));
  vec4 g = texture(uGlow, q);
  return g.rgb * g.a + sr * smoothstep(uThr, uThr + 0.25, luma) * uSceneGain;
}

void main() {
  vec3 c = tapLight(vUv) * 0.40
    + (tapLight(vUv + uPx * vec2( 1.0,  1.0))
     + tapLight(vUv + uPx * vec2(-1.0,  1.0))
     + tapLight(vUv + uPx * vec2( 1.0, -1.0))
     + tapLight(vUv + uPx * vec2(-1.0, -1.0))) * 0.15;
  o = vec4(c, 1.0);
}`;

  // Pass 2a：金字塔逐级盒式下采样
  const DOWN_FS = `#version 300 es
precision highp float;
in vec2 vUv;
out vec4 o;
uniform sampler2D uSrc;
uniform vec2 uPx;

void main() {
  vec3 c = texture(uSrc, vUv).rgb * 0.25
    + (texture(uSrc, vUv + uPx * vec2( 1.0,  1.0)).rgb
     + texture(uSrc, vUv + uPx * vec2(-1.0,  1.0)).rgb
     + texture(uSrc, vUv + uPx * vec2( 1.0, -1.0)).rgb
     + texture(uSrc, vUv + uPx * vec2(-1.0, -1.0)).rgb) * 0.1875;
  o = vec4(c, 1.0);
}`;

  // Pass 2b：9-tap 可分离高斯模糊
  const BLUR_FS = `#version 300 es
precision highp float;
in vec2 vUv;
out vec4 o;
uniform sampler2D uSrc;
uniform vec2 uDir;

void main() {
  float w[5] = float[](0.22702703, 0.19459459, 0.12162162, 0.05405405, 0.01621622);
  vec3 c = texture(uSrc, vUv).rgb * w[0];
  for (int i = 1; i < 5; i++) {
    vec2 off = uDir * float(i) * 1.45;
    c += (texture(uSrc, vUv + off).rgb + texture(uSrc, vUv - off).rgb) * w[i];
  }
  o = vec4(c, 1.0);
}`;

  // Pass 3：显像管综合显影（色度偏移 + Bloom/Halation + 字幕入管 + 3px 扫描线 + RGB 荧光栅）
  const COMP_FS = `#version 300 es
precision highp float;
in vec2 vUv;
out vec4 o;

uniform sampler2D uScene;
uniform sampler2D uGlow;
uniform sampler2D uB1;
uniform sampler2D uB2;
uniform sampler2D uB3;
uniform sampler2D uB4;
uniform sampler2D uSubs;

uniform vec2 uRes;
uniform vec3 uScreenCol;
uniform float uFrame;
uniform float uBloom;
uniform float uHalo;
uniform float uScan;
uniform float uGrille;
uniform float uBleed;
uniform float uRShift;
uniform float uPower;
uniform float uTrack;
uniform float uBeatKick;
uniform float uOverlay;
uniform float uHasSubs;

float h1(float n) {
  return fract(sin(n * 127.1 + 311.7) * 43758.5453123);
}

float h2(vec2 p) {
  return fract(sin(dot(p, vec2(12.9898, 78.233))) * 43758.5453123);
}

vec3 rgb2ycc(vec3 c) {
  float y = dot(c, vec3(0.299, 0.587, 0.114));
  return vec3(y, (c.b - y) * 0.564, (c.r - y) * 0.713);
}

vec3 ycc2rgb(vec3 v) {
  return vec3(
    v.x + 1.403 * v.z,
    v.x - 0.344 * v.y - 0.714 * v.z,
    v.x + 1.773 * v.y
  );
}

vec4 sampleSignal(vec2 q, bool overlayMode) {
  vec2 px = 1.0 / uRes;
  vec4 s0 = texture(uScene, q);
  vec3 base0 = overlayMode ? (s0.rgb * s0.a) : mix(uScreenCol, s0.rgb, s0.a);
  vec4 sx1 = texture(uScene, q + vec2(px.x, 0.0));
  vec4 sx2 = texture(uScene, q - vec2(px.x, 0.0));
  vec4 sy1 = texture(uScene, q + vec2(0.0, px.y));
  vec4 sy2 = texture(uScene, q - vec2(0.0, px.y));
  vec3 softRgb = (
    (overlayMode ? sx1.rgb * sx1.a : mix(uScreenCol, sx1.rgb, sx1.a)) +
    (overlayMode ? sx2.rgb * sx2.a : mix(uScreenCol, sx2.rgb, sx2.a)) +
    (overlayMode ? sy1.rgb * sy1.a : mix(uScreenCol, sy1.rgb, sy1.a)) +
    (overlayMode ? sy2.rgb * sy2.a : mix(uScreenCol, sy2.rgb, sy2.a))
  ) * 0.25;

  float Y = rgb2ycc(mix(base0, softRgb, 0.18)).x;
  float cb = 0.0;
  float cr = 0.0;
  float n = 0.0;
  float halfBleed = uBleed * 0.5;

  for (int i = -4; i <= 4; i++) {
    float fi = float(i);
    if (abs(fi) > halfBleed) continue;
    vec4 sc = texture(uScene, q + vec2(fi * px.x, 0.0));
    vec4 sr = texture(uScene, q + vec2((fi - uRShift) * px.x, 0.0));
    vec3 cc = overlayMode ? (sc.rgb * sc.a) : mix(uScreenCol, sc.rgb, sc.a);
    vec3 crRgb = overlayMode ? (sr.rgb * sr.a) : mix(uScreenCol, sr.rgb, sr.a);
    cb += rgb2ycc(cc).y;
    cr += rgb2ycc(crRgb).z;
    n += 1.0;
  }
  vec3 rec = ycc2rgb(vec3(Y, cb / max(n, 1.0), cr / max(n, 1.0)));
  return vec4(clamp(rec, 0.0, 1.0), s0.a);
}

void main() {
  bool isOverlay = uOverlay > 0.5;
  vec2 q = vUv;

  // 1) 显像管开关机物理几何收缩（先竖向压成亮线，再横向收为电子亮点）
  float sx = 1.0;
  float sy = 1.0;
  float powerBoost = 0.0;
  if (uPower < 0.999) {
    sx = smoothstep(0.0, 0.30, uPower);
    sy = max(0.003, smoothstep(0.30, 1.0, uPower));
    powerBoost = pow(1.0 - sy, 3.0);
    q = vec2(0.5 + (q.x - 0.5) / max(sx, 0.001), 0.5 + (q.y - 0.5) / sy);
  }

  // 2) 可选磁带寻迹横条扰动
  float trackBand = 0.0;
  if (uTrack > 0.001) {
    float bandY = fract(h1(floor(uFrame)) * 0.72 + 0.14);
    trackBand = smoothstep(0.075, 0.0, abs(vUv.y - bandY));
    float row = floor(vUv.y * uRes.y * 0.5);
    q.x += (h1(row * 0.13 + uFrame * 7.1) - 0.5) * 0.014 * uTrack * (1.0 + trackBand * 4.5);
    q.x += trackBand * uTrack * 0.025 * sin(uFrame * 3.1);
  }

  bool inBounds = (q.x >= 0.0 && q.x <= 1.0 && q.y >= 0.0 && q.y <= 1.0);
  vec2 qc = clamp(q, vec2(0.0), vec2(1.0));

  vec4 sig = inBounds ? sampleSignal(qc, isOverlay) : vec4(0.0);
  vec4 glowSrc = inBounds ? texture(uGlow, qc) : vec4(0.0);
  vec3 c = sig.rgb * 1.05 + glowSrc.rgb * glowSrc.a * 0.45;

  // 3) 4 级高斯 Bloom + 橙红 Halation
  vec3 B = texture(uB1, qc).rgb * 0.55
         + texture(uB2, qc).rgb * 0.58
         + texture(uB3, qc).rgb * 0.48
         + texture(uB4, qc).rgb * 0.38;
  vec3 Hh = (texture(uB3, qc).rgb + texture(uB4, qc).rgb * 1.25) * vec3(1.0, 0.34, 0.16);
  float kickGain = 1.0 + uBeatKick * 0.35;
  if (inBounds) {
    c += (B * uBloom + Hh * uHalo) * kickGain;
  }

  // 4) 字幕共入显像管（在扫描线与荧光栅之前合入，真实成为磷屏一部分）
  vec4 subSample = (uHasSubs > 0.5 && inBounds) ? texture(uSubs, qc) : vec4(0.0);
  if (subSample.a > 1e-3) {
    c = mix(c, subSample.rgb, subSample.a);
  }

  // 近距磷光外溢
  vec3 phosphorSpill = texture(uB1, qc).rgb * 0.6 + texture(uB2, qc).rgb * 0.4;
  if (inBounds) {
    c += 0.32 * max(phosphorSpill - 0.14, 0.0);
  }
  c = clamp(c, 0.0, 1.0);

  // 像素坐标 P 用于 3px 扫描线与 RGB 荧光栅
  vec2 P = vec2(gl_FragCoord.x, uRes.y - gl_FragCoord.y);

  // 5) 3px 动态扫描线（高光区荧光膨胀，暗缝自动变窄）
  float L = dot(c, vec3(0.299, 0.587, 0.114));
  float scanPhase = 0.5 - 0.5 * cos(6.2831853 * P.y / 3.0);
  float scanMul = 1.0 - uScan * scanPhase * (1.0 - 0.58 * L);

  // 6) RGB 垂直荧光栅（Aperture Grille）
  int gx = int(mod(floor(P.x), 3.0));
  vec3 grilleMul = vec3(1.0 - uGrille);
  if (gx == 0) grilleMul.r = 1.0 + uGrille * 2.0;
  else if (gx == 1) grilleMul.g = 1.0 + uGrille * 2.0;
  else grilleMul.b = 1.0 + uGrille * 2.0;

  if (isOverlay) {
    // 透明叠层模式：背景严格透明，仅显影内容、字幕与真实磷光红晕
    float bloomEnergy = max(B.r, max(B.g, B.b)) * 0.90 + max(Hh.r, max(Hh.g, Hh.b)) * 0.55;
    float bloomA = smoothstep(0.018, 0.28, bloomEnergy) * 0.82;
    float baseA = max(max(sig.a, glowSrc.a), subSample.a);
    float powerLine = powerBoost * smoothstep(0.007, 0.0, abs(vUv.y - 0.5)) * step(abs(vUv.x - 0.5), sx * 0.5);
    float totalA = clamp(max(max(baseA, bloomA), powerLine), 0.0, 1.0);
    if (!inBounds && powerLine <= 0.001) totalA = 0.0;

    if (totalA < 0.005) {
      o = vec4(0.0);
      return;
    }
    vec3 outRgb = c * scanMul * grilleMul + powerLine * vec3(0.85, 0.94, 1.0);
    // 反归一化以免预乘过暗，再输出标准预乘 RGBA
    vec3 straight = clamp(outRgb / max(totalA, 0.35), 0.0, 1.0);
    o = vec4(straight * totalA, totalA);
    return;
  }

  // 全屏成片模式：显像管暗部微抬 + 模拟信号噪点 + 扫描线 + 荧光栅 + 四角玻璃暗角 + 开关机亮线
  if (!inBounds) c = vec3(0.0);
  c = c * 0.96 + vec3(0.012, 0.014, 0.022); // 显像管未完全熄灭的微弱余辉底
  c += (h2(P + uFrame * 17.0) - 0.5) * 0.018;
  if (uTrack > 0.001 && trackBand > 0.01) {
    float nz = h2(vec2(floor(P.x / 3.0), floor(P.y / 2.0)) + uFrame * 31.0);
    c = mix(c, vec3(nz), trackBand * 0.70 * uTrack);
  }

  c *= scanMul;
  c *= grilleMul;

  // 四角自然玻璃衰减（不做夸张假黑框）
  vec2 u2 = (vUv - 0.5) * 2.0;
  c *= 1.0 - 0.24 * (u2.x * u2.x * u2.y * u2.y * 1.8 + 0.24 * (u2.x * u2.x + u2.y * u2.y));
  c *= 1.0 + (h1(uFrame * 0.73) - 0.5) * 0.010;

  if (powerBoost > 0.001) {
    float lineGlow = smoothstep(0.006, 0.0, abs(vUv.y - 0.5)) * step(abs(vUv.x - 0.5), sx * 0.5);
    c = c * (1.0 + powerBoost * 1.5) + powerBoost * vec3(0.85, 0.92, 1.0) * lineGlow;
  }

  o = vec4(clamp(c, 0.0, 1.0), 1.0);
}`;

  function createCrtPhosphorCompositor(canvas, opts, meta) {
    const util = NS.Compositors._util;
    const cfg = opts || {};
    const W = Math.max(2, Math.round(canvas.width || cfg.width || 1080));
    const H = Math.max(2, Math.round(canvas.height || cfg.height || 1920));
    if (canvas.width !== W) canvas.width = W;
    if (canvas.height !== H) canvas.height = H;

    const layers = util.buildLayerBundle(W, H, ["scene", "glow"], "scene", "glow");
    const screenCol = util.hexToRgb01(cfg.screenColor || meta.palette.screen);

    let initialized = false;
    let gl = null;
    let ctx2d = null;
    let tri = null;
    let progs = null;
    let texScene = null;
    let texGlow = null;
    let texSubs = null;
    let pyramid = [];
    let pyramidW = 0;
    let pyramidH = 0;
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

    function freePyramid() {
      if (!gl || !pyramid.length) return;
      for (let i = 0; i < pyramid.length; i++) {
        gl.deleteFramebuffer(pyramid[i].a.fbo);
        gl.deleteTexture(pyramid[i].a.tex);
        gl.deleteFramebuffer(pyramid[i].b.fbo);
        gl.deleteTexture(pyramid[i].b.tex);
      }
      pyramid = [];
    }

    function ensurePyramid(w, h) {
      if (pyramid.length && pyramidW === w && pyramidH === h) return;
      freePyramid();
      const divs = [2, 4, 8, 16];
      for (let i = 0; i < divs.length; i++) {
        const lw = Math.max(2, Math.ceil(w / divs[i]));
        const lh = Math.max(2, Math.ceil(h / divs[i]));
        pyramid.push({
          a: util.createFBO(gl, lw, lh),
          b: util.createFBO(gl, lw, lh),
        });
      }
      pyramidW = w;
      pyramidH = h;
    }

    function init() {
      if (initialized) return { backend: inst.backend, width: canvas.width, height: canvas.height };
      gl = util.acquireWebGL2(canvas, cfg);
      if (gl) {
        try {
          progs = {
            pre: util.compileProgram(gl, util.FULLSCREEN_VS, PRE_FS),
            down: util.compileProgram(gl, util.FULLSCREEN_VS, DOWN_FS),
            blur: util.compileProgram(gl, util.FULLSCREEN_VS, BLUR_FS),
            comp: util.compileProgram(gl, util.FULLSCREEN_VS, COMP_FS),
          };
          tri = util.createFullscreenTriangle(gl);
          texScene = util.createTexture2D(gl, 0, 0, true);
          texGlow = util.createTexture2D(gl, 0, 0, true);
          texSubs = util.createTexture2D(gl, 0, 0, true);
          ensurePyramid(canvas.width, canvas.height);

          U = {
            pre: {
              uScene: gl.getUniformLocation(progs.pre, "uScene"),
              uGlow: gl.getUniformLocation(progs.pre, "uGlow"),
              uPx: gl.getUniformLocation(progs.pre, "uPx"),
              uThr: gl.getUniformLocation(progs.pre, "uThr"),
              uSceneGain: gl.getUniformLocation(progs.pre, "uSceneGain"),
            },
            down: {
              uSrc: gl.getUniformLocation(progs.down, "uSrc"),
              uPx: gl.getUniformLocation(progs.down, "uPx"),
            },
            blur: {
              uSrc: gl.getUniformLocation(progs.blur, "uSrc"),
              uDir: gl.getUniformLocation(progs.blur, "uDir"),
            },
            comp: {},
          };
          const compNames = [
            "uScene", "uGlow", "uB1", "uB2", "uB3", "uB4", "uSubs",
            "uRes", "uScreenCol", "uFrame", "uBloom", "uHalo", "uScan",
            "uGrille", "uBleed", "uRShift", "uPower", "uTrack",
            "uBeatKick", "uOverlay", "uHasSubs",
          ];
          for (let i = 0; i < compNames.length; i++) {
            U.comp[compNames[i]] = gl.getUniformLocation(progs.comp, compNames[i]);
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
      if (gl && !gl.isContextLost()) {
        ensurePyramid(rw, rh);
      }
    }

    function bindTex(unit, tex) {
      gl.activeTexture(gl.TEXTURE0 + unit);
      gl.bindTexture(gl.TEXTURE_2D, tex);
    }

    function drawTo(target, fullW, fullH) {
      if (target) {
        gl.bindFramebuffer(gl.FRAMEBUFFER, target.fbo);
        gl.viewport(0, 0, target.w, target.h);
      } else {
        gl.bindFramebuffer(gl.FRAMEBUFFER, null);
        gl.viewport(0, 0, fullW, fullH);
      }
      gl.drawArrays(gl.TRIANGLES, 0, 3);
    }

    function renderCanvas2D(t, params) {
      const w = canvas.width;
      const h = canvas.height;
      const overlayAlpha = Boolean(params.overlayAlpha);

      ctx2d.save();
      ctx2d.setTransform(1, 0, 0, 1, 0, 0);
      ctx2d.clearRect(0, 0, w, h);

      if (!overlayAlpha) {
        ctx2d.fillStyle = meta.palette.screen;
        ctx2d.fillRect(0, 0, w, h);
      }

      ctx2d.drawImage(layers.scene, 0, 0);
      ctx2d.save();
      ctx2d.globalCompositeOperation = "lighter";
      ctx2d.filter = "blur(6px)";
      ctx2d.globalAlpha = 0.72;
      ctx2d.drawImage(layers.glow, 0, 0);
      ctx2d.restore();

      if (params.subsCanvas) {
        ctx2d.drawImage(params.subsCanvas, 0, 0, w, h);
      }

      if (!overlayAlpha) {
        // 3px 扫描线
        ctx2d.fillStyle = "rgba(0,0,0,0.18)";
        for (let y = 0; y < h; y += 3) {
          ctx2d.fillRect(0, y, w, 1);
        }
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

      ensurePyramid(w, h);

      const overlayAlpha = Boolean(optsRun.overlayAlpha);
      const trans = util.resolveTransition(optsRun.transition, w, h, meta.native_transition);
      const beatKick = util.clamp(Number(optsRun.beatKick) || 0, 0, 1.5);
      const frameNum = tt * (cfg.cadenceFps || meta.default_cadence_fps);

      // 根据媒介转场映射 power / track 参数
      let power = optsRun.power !== undefined ? util.clamp(Number(optsRun.power), 0, 1) : 1.0;
      let track = optsRun.track !== undefined ? util.clamp(Number(optsRun.track), 0, 1) : 0.0;
      if (trans.active) {
        if (trans.type === "tape_track") {
          track = Math.max(track, Math.sin(trans.progress * Math.PI));
        } else {
          // crt_power: 0 -> 0.5 关机收缩，0.5 -> 1.0 重新展开点亮
          power = Math.min(power, Math.abs(trans.progress * 2.0 - 1.0));
        }
      }

      gl.disable(gl.BLEND);
      // 统一 flipY=true，使 2D Canvas 顶边映射至 WebGL vUv.y=1，全程零倒置
      util.uploadCanvasTexture(gl, 0, texScene, layers.scene, true);
      util.uploadCanvasTexture(gl, 1, texGlow, layers.glow, true);
      if (optsRun.subsCanvas) {
        util.uploadCanvasTexture(gl, 2, texSubs, optsRun.subsCanvas, true);
      }

      gl.bindVertexArray(tri.vao);

      // Pass 1: 高光与光源提取 -> L0.a
      gl.useProgram(progs.pre);
      bindTex(0, texScene);
      bindTex(1, texGlow);
      gl.uniform1i(U.pre.uScene, 0);
      gl.uniform1i(U.pre.uGlow, 1);
      gl.uniform2f(U.pre.uPx, 1 / w, 1 / h);
      gl.uniform1f(U.pre.uThr, Number(optsRun.thr !== undefined ? optsRun.thr : 0.65));
      gl.uniform1f(U.pre.uSceneGain, Number(optsRun.sceneGain !== undefined ? optsRun.sceneGain : 0.35));
      drawTo(pyramid[0].a, w, h);

      // Pass 2: 4 级金字塔下采样 + 水平/垂直可分离高斯模糊
      for (let i = 0; i < pyramid.length; i++) {
        const lv = pyramid[i];
        if (i > 0) {
          const prev = pyramid[i - 1].a;
          gl.useProgram(progs.down);
          bindTex(0, prev.tex);
          gl.uniform1i(U.down.uSrc, 0);
          gl.uniform2f(U.down.uPx, 1 / prev.w, 1 / prev.h);
          drawTo(lv.a, w, h);
        }
        gl.useProgram(progs.blur);
        gl.uniform1i(U.blur.uSrc, 0);
        bindTex(0, lv.a.tex);
        gl.uniform2f(U.blur.uDir, 1 / lv.a.w, 0);
        drawTo(lv.b, w, h);

        bindTex(0, lv.b.tex);
        gl.uniform2f(U.blur.uDir, 0, 1 / lv.a.h);
        drawTo(lv.a, w, h);
      }

      // Pass 3: 显像管物理显影合成
      gl.bindFramebuffer(gl.FRAMEBUFFER, null);
      gl.viewport(0, 0, w, h);
      gl.clearColor(0, 0, 0, overlayAlpha ? 0 : 1);
      gl.clear(gl.COLOR_BUFFER_BIT);

      gl.useProgram(progs.comp);
      bindTex(0, texScene);
      bindTex(1, texGlow);
      bindTex(2, pyramid[0].a.tex);
      bindTex(3, pyramid[1].a.tex);
      bindTex(4, pyramid[2].a.tex);
      bindTex(5, pyramid[3].a.tex);
      bindTex(6, texSubs);

      gl.uniform1i(U.comp.uScene, 0);
      gl.uniform1i(U.comp.uGlow, 1);
      gl.uniform1i(U.comp.uB1, 2);
      gl.uniform1i(U.comp.uB2, 3);
      gl.uniform1i(U.comp.uB3, 4);
      gl.uniform1i(U.comp.uB4, 5);
      gl.uniform1i(U.comp.uSubs, 6);

      gl.uniform2f(U.comp.uRes, w, h);
      gl.uniform3f(U.comp.uScreenCol, screenCol[0], screenCol[1], screenCol[2]);
      gl.uniform1f(U.comp.uFrame, frameNum);
      gl.uniform1f(U.comp.uBloom, Number(optsRun.bloom !== undefined ? optsRun.bloom : 0.85));
      gl.uniform1f(U.comp.uHalo, Number(optsRun.halo !== undefined ? optsRun.halo : 0.26));
      gl.uniform1f(U.comp.uScan, Number(optsRun.scan !== undefined ? optsRun.scan : 0.20));
      gl.uniform1f(U.comp.uGrille, Number(optsRun.grille !== undefined ? optsRun.grille : 0.06));
      gl.uniform1f(U.comp.uBleed, Number(optsRun.bleed !== undefined ? optsRun.bleed : 6.0));
      gl.uniform1f(U.comp.uRShift, Number(optsRun.rshift !== undefined ? optsRun.rshift : 2.0));
      gl.uniform1f(U.comp.uPower, power);
      gl.uniform1f(U.comp.uTrack, track);
      gl.uniform1f(U.comp.uBeatKick, beatKick);
      gl.uniform1f(U.comp.uOverlay, overlayAlpha ? 1.0 : 0.0);
      gl.uniform1f(U.comp.uHasSubs, optsRun.subsCanvas ? 1.0 : 0.0);

      drawTo(null, w, h);
      gl.bindVertexArray(null);
    }

    function dispose() {
      if (gl) {
        freePyramid();
        if (texScene) gl.deleteTexture(texScene);
        if (texGlow) gl.deleteTexture(texGlow);
        if (texSubs) gl.deleteTexture(texSubs);
        if (tri) {
          gl.deleteBuffer(tri.buf);
          gl.deleteVertexArray(tri.vao);
        }
        if (progs) {
          gl.deleteProgram(progs.pre);
          gl.deleteProgram(progs.down);
          gl.deleteProgram(progs.blur);
          gl.deleteProgram(progs.comp);
        }
      }
      initialized = false;
    }

    return inst;
  }

  if (NS.Compositors && typeof NS.Compositors.registerCompositor === "function") {
    NS.Compositors.registerCompositor(META, createCrtPhosphorCompositor);
  } else {
    NS._compositorPending = NS._compositorPending || [];
    NS._compositorPending.push({ meta: META, factory: createCrtPhosphorCompositor });
  }

  return { meta: META, create: createCrtPhosphorCompositor };
});
