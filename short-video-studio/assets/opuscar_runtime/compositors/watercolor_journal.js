/* compositors/watercolor_journal.js — 300g 冷压水彩手账物理合成器 (WebGL2 + Canvas2D 降级)
 * 物理特性：世界锚定 300g 冷压棉纸凹凸小坑与浮雕微光、水彩湿画颜料向边缘回流形成水渍暗圈、
 * 凹坑颜料沉淀（granulation）与透明减色正片叠底混合、针管笔手账线条层、物理折页/翻页转场、透明叠层模式。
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
    id: "watercolor_journal",
    name_cn: "水彩手账",
    surface_tone: "paper",
    default_cadence_fps: 12,
    sound_family: "watercolor_journal",
    native_transition: "page_fold",
    palette: {
      paper: "#f7f3e8",
      cobalt: "#326496",
      sage: "#4d7c66",
      ochre: "#c9853b",
      rose: "#b8555e",
      ink: "#2a2826",
    },
  };

  const WATERCOLOR_FS = `#version 300 es
precision highp float;

uniform sampler2D uWash;
uniform sampler2D uInk;
uniform sampler2D uSubs;
uniform vec2 uRes;
uniform vec3 uPaper;      // 世界锚定冷压纸坐标 (ox, oy, zoom)
uniform vec3 uPaperCol;
uniform float uBoil;      // 12fps 拍二索引
uniform float uBeatKick;
uniform float uOverlay;
uniform float uHasSubs;
uniform vec2 uTrans;      // (progress 0..1, active)

out vec4 o;

float hash21(vec2 p) {
  p = fract(p * vec2(159.37, 389.19));
  p += dot(p, p + 29.71);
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
  float s = 0.0, w = 0.5;
  for (int i = 0; i < 4; i++) {
    s += w * vnoise(p);
    p = p * 2.05 + vec2(14.3, 21.7);
    w *= 0.5;
  }
  return s;
}

// 300g 冷压水彩纸高度场（圆润棉纸凹凸坑）
float coldPressHeight(vec2 p) {
  float coarse = vnoise(p * 0.14) * 0.55 + vnoise(p * 0.29 + vec2(7.3, 3.1)) * 0.30;
  float fine = vnoise(p * 0.62 + vec2(19.1, 11.4)) * 0.15;
  return coarse + fine;
}

const vec2 RING8[8] = vec2[](
  vec2( 1.0,  0.0), vec2(-1.0,  0.0), vec2( 0.0,  1.0), vec2( 0.0, -1.0),
  vec2( 0.707,  0.707), vec2(-0.707,  0.707), vec2( 0.707, -0.707), vec2(-0.707, -0.707)
);

void main() {
  vec2 fc = vec2(gl_FragCoord.x, uRes.y - gl_FragCoord.y);
  vec2 wp = (fc - uRes * 0.5) / max(0.15, uPaper.z) + uPaper.xy;
  vec2 uv = fc / uRes;

  // 1) 300g 冷压纸凹凸高度与斜向浮雕微光（左上 45° 自然窗光）
  float fineScale = clamp(uPaper.z * 1.15, 0.0, 1.0);
  float h0 = coldPressHeight(wp);
  float hx = coldPressHeight(wp + vec2(1.8, 0.0));
  float hy = coldPressHeight(wp + vec2(0.0, 1.8));
  float relief = ((h0 - hx) * 0.65 + (h0 - hy) * 0.75) * 0.26 * fineScale;
  float paperCloud = (fbm(wp * 0.004) - 0.5) * 0.045;
  vec3 paperCol = clamp(uPaperCol * (1.0 + paperCloud + relief), 0.0, 1.0);

  // 2) 水彩湿画层：水波微位移 + 8 点双环采样计算边沿积水暗圈（cauliflower / pigment backrun）
  float spreadR = 6.2 + uBeatKick * 3.0;
  vec2 wobble = (vec2(fbm(wp * 0.015 + uBoil * 0.04), fbm(wp * 0.015 + vec2(23.1, 9.7) + uBoil * 0.04)) - 0.5) * spreadR * 1.15;
  vec2 q = clamp(fc + wobble, vec2(0.0), uRes);

  vec4 centerW = texture(uWash, q / uRes);
  float innerA = 0.0;
  float outerA = 0.0;
  vec3 colorAccum = vec3(0.0);
  float colorW = 0.0;

  for (int i = 0; i < 8; i++) {
    vec2 pIn = clamp(q + RING8[i] * spreadR * 0.48, vec2(0.0), uRes);
    vec2 pOut = clamp(q + RING8[i] * spreadR * 1.28, vec2(0.0), uRes);
    vec4 sIn = texture(uWash, pIn / uRes);
    vec4 sOut = texture(uWash, pOut / uRes);
    innerA += sIn.a;
    outerA += sOut.a;
    colorAccum += sIn.rgb * sIn.a;
    colorW += sIn.a;
  }
  innerA /= 8.0;
  outerA /= 8.0;

  // 核心水彩物理：内有外无处形成干涸积水暗圈
  float backrunRing = max(0.0, innerA - outerA);
  float washMask = clamp(mix(centerW.a, innerA, 0.52), 0.0, 1.0);
  vec3 pigmentRgb = colorW > 1e-4 ? (colorAccum / colorW) : centerW.rgb;

  // 透明水彩中心变通透、边缘水痕加深增饱和 + 冷压纸凹坑颜料沉淀（granulation）
  float pit = clamp(1.0 - h0, 0.0, 1.0); // 纸坑越深颜料沉淀越多
  float gran = 0.80 + 0.34 * pit;
  float edgeDarken = clamp(backrunRing * 2.15, 0.0, 0.72);
  float effectiveDensity = clamp(washMask * (0.68 + 0.24 * gran) + edgeDarken * 0.58, 0.0, 1.0);

  // 边缘颜料更浓深，内部更清透
  vec3 saturatedPigment = clamp(mix(pigmentRgb, pigmentRgb * pigmentRgb * 0.88, edgeDarken * 0.85), 0.0, 1.0);
  // 干画偶发飞白：纸峰最高处微微透纸白
  float dryPeakSkip = smoothstep(0.76, 0.94, h0) * (1.0 - washMask * 0.72) * 0.36;
  effectiveDensity = clamp(effectiveDensity * (1.0 - dryPeakSkip), 0.0, 1.0);

  // 3) 针管笔手账墨线层（微弱 12fps 手绘纸纹咬合）
  vec2 inkJit = (vec2(vnoise(wp * 0.55 + uBoil * 0.19), vnoise(wp * 0.55 + vec2(4.1, 8.7) + uBoil * 0.19)) - 0.5) * 1.1;
  vec4 inkSample = texture(uInk, clamp(fc + inkJit, vec2(0.0), uRes) / uRes);
  float inkA = clamp(inkSample.a * (0.86 + 0.14 * smoothstep(0.18, 0.75, h0)), 0.0, 1.0);

  // 4) 物理折页/翻页转场（page_fold）
  float foldShade = 0.0;
  float foldHighlight = 0.0;
  float pageTurnMask = 0.0;
  if (uTrans.y > 0.5) {
    float p = uTrans.x;
    // 沿微倾斜轴从右向左翻折手账厚纸
    float axis = (fc.x * 0.93 + fc.y * 0.16) / (uRes.x * 0.93 + uRes.y * 0.16);
    float crease = mix(1.08, -0.08, p);
    float dFold = axis - crease;
    // 折痕处弧形纸面受光高光 + 折页右侧纸背投影
    foldHighlight = exp(-pow(dFold / 0.032, 2.0)) * 0.22;
    foldShade = smoothstep(0.0, 0.09, dFold) * (1.0 - smoothstep(0.09, 0.22, dFold)) * 0.34;
    pageTurnMask = smoothstep(-0.008, 0.012, dFold);
  }

  vec4 subSample = uHasSubs > 0.5 ? texture(uSubs, uv) : vec4(0.0);

  if (uOverlay > 0.5) {
    // 透明叠层模式：背景严格透明，仅显影水彩晕染暗圈与针管笔手账线条
    float totalA = clamp(1.0 - (1.0 - effectiveDensity) * (1.0 - inkA), 0.0, 1.0);
    vec3 outRgb = saturatedPigment;
    if (inkA > 1e-3) {
      outRgb = mix(outRgb, inkSample.rgb, inkA / max(totalA, 1e-4));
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

  // 全屏成片模式：水彩透明减色正片叠底在 300g 冷压纸上 + 针管笔层 + 物理折页转场
  vec3 washComp = paperCol * mix(vec3(1.0), saturatedPigment, effectiveDensity);
  vec3 col = mix(washComp, inkSample.rgb * (0.94 + 0.06 * paperCol), inkA);

  if (uTrans.y > 0.5) {
    // 翻折后的厚水彩纸背面暖纸色 + 折痕高光与投影
    vec3 backPaper = uPaperCol * vec3(0.95, 0.93, 0.89) * (1.0 + relief * 0.8);
    col = mix(col, backPaper, pageTurnMask * 0.82);
    col *= 1.0 - foldShade;
    col += vec3(0.98, 0.96, 0.92) * foldHighlight;
  }

  if (subSample.a > 1e-3) {
    col = mix(col, subSample.rgb, subSample.a);
  }

  // 手账装订边缘极柔和暖暗角
  vec2 ndc = uv - 0.5;
  col *= 1.0 - 0.14 * dot(ndc, ndc);

  o = vec4(clamp(col, 0.0, 1.0), 1.0);
}`;

  function createWatercolorCompositor(canvas, opts, meta) {
    const util = NS.Compositors._util;
    const cfg = opts || {};
    const W = Math.max(2, Math.round(canvas.width || cfg.width || 1080));
    const H = Math.max(2, Math.round(canvas.height || cfg.height || 1920));
    if (canvas.width !== W) canvas.width = W;
    if (canvas.height !== H) canvas.height = H;

    const layers = util.buildLayerBundle(W, H, ["wash", "ink"], "wash", "ink");
    const paperCol = util.hexToRgb01(cfg.paperColor || meta.palette.paper);

    let initialized = false;
    let gl = null;
    let ctx2d = null;
    let prog = null;
    let tri = null;
    let texWash = null;
    let texInk = null;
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
          prog = util.compileProgram(gl, util.FULLSCREEN_VS, WATERCOLOR_FS);
          tri = util.createFullscreenTriangle(gl);
          texWash = util.createTexture2D(gl, 0, 0, true);
          texInk = util.createTexture2D(gl, 0, 0, true);
          texSubs = util.createTexture2D(gl, 0, 0, true);
          const names = [
            "uWash", "uInk", "uSubs", "uRes", "uPaper", "uPaperCol",
            "uBoil", "uBeatKick", "uOverlay", "uHasSubs", "uTrans",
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
      const trans = util.resolveTransition(params.transition, w, h, meta.native_transition);

      ctx2d.save();
      ctx2d.setTransform(1, 0, 0, 1, 0, 0);
      ctx2d.clearRect(0, 0, w, h);

      if (!overlayAlpha) {
        ctx2d.fillStyle = meta.palette.paper;
        ctx2d.fillRect(0, 0, w, h);
      }

      ctx2d.save();
      ctx2d.globalCompositeOperation = overlayAlpha ? "source-over" : "multiply";
      ctx2d.globalAlpha = 0.86;
      ctx2d.drawImage(layers.wash, 0, 0);
      ctx2d.restore();

      ctx2d.drawImage(layers.ink, 0, 0);

      if (trans.active) {
        const fx = (1 - trans.progress) * w;
        const grad = ctx2d.createLinearGradient(fx - 40, 0, fx + 50, 0);
        grad.addColorStop(0, "rgba(0,0,0,0)");
        grad.addColorStop(0.5, "rgba(80,68,54,0.28)");
        grad.addColorStop(1, "rgba(247,243,232,0.75)");
        ctx2d.fillStyle = grad;
        ctx2d.fillRect(fx - 40, 0, w - fx + 40, h);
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

      gl.bindFramebuffer(gl.FRAMEBUFFER, null);
      gl.viewport(0, 0, w, h);
      gl.disable(gl.BLEND);
      gl.clearColor(0, 0, 0, overlayAlpha ? 0 : 1);
      gl.clear(gl.COLOR_BUFFER_BIT);

      gl.useProgram(prog);
      util.uploadCanvasTexture(gl, 0, texWash, layers.wash, false);
      util.uploadCanvasTexture(gl, 1, texInk, layers.ink, false);
      if (optsRun.subsCanvas) {
        util.uploadCanvasTexture(gl, 2, texSubs, optsRun.subsCanvas, false);
      }

      gl.uniform1i(U.uWash, 0);
      gl.uniform1i(U.uInk, 1);
      gl.uniform1i(U.uSubs, 2);
      gl.uniform2f(U.uRes, w, h);
      gl.uniform3f(U.uPaper, pCoords[0], pCoords[1], pCoords[2]);
      gl.uniform3f(U.uPaperCol, paperCol[0], paperCol[1], paperCol[2]);
      gl.uniform1f(U.uBoil, boil);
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
        if (texWash) gl.deleteTexture(texWash);
        if (texInk) gl.deleteTexture(texInk);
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
    NS.Compositors.registerCompositor(META, createWatercolorCompositor);
  } else {
    NS._compositorPending = NS._compositorPending || [];
    NS._compositorPending.push({ meta: META, factory: createWatercolorCompositor });
  }

  return { meta: META, create: createWatercolorCompositor };
});
