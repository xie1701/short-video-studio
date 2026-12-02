/* compositors/ink_wash_paper.js — 宣纸水墨物理合成器 (WebGL2 + Canvas2D 降级)
 * 物理特性：世界锚定生宣三向桑皮纤维与云斑、12 点双环湿墨扩散、edge = max(0, a - b) 积墨水痕、
 * 干笔纸齿飞白啃蚀、朱砂印泥不均匀渗透正片叠底、fBM 径向墨韵溶切转场、支持全屏与透明叠层双模式。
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
    id: "ink_wash_paper",
    name_cn: "宣纸水墨",
    surface_tone: "paper",
    default_cadence_fps: 12,
    sound_family: "guqin_ink",
    native_transition: "ink_bloom",
    palette: {
      paper: "#f2ece0",
      inkDeep: "#141210",
      inkMid: "#6c7379",
      cinnabar: "#b8332a",
      ochre: "#8f6b47",
    },
  };

  const INK_FS = `#version 300 es
precision highp float;

uniform sampler2D uWet;
uniform sampler2D uDry;
uniform sampler2D uSeal;
uniform sampler2D uSubs;
uniform vec2 uRes;
uniform vec3 uPaper;       // world-anchored paper coords: (ox, oy, zoom)
uniform vec3 uPaperCol;
uniform float uBleed;      // wet ink bleed radius px
uniform float uRim;        // jimo (积墨) pooling strength
uniform float uBoil;       // 12fps boil index
uniform float uOverlay;    // >0.5 transparent overlay mode
uniform float uHasSubs;
uniform vec4 uTrans;       // (cx, cy, progress 0..1, active)
uniform float uBeatKick;

out vec4 o;

float hash21(vec2 p) {
  p = fract(p * vec2(127.31, 419.17));
  p += dot(p, p + 37.43);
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
  float s = 0.0;
  float w = 0.5;
  for (int i = 0; i < 4; i++) {
    s += w * vnoise(p);
    p = p * 2.04 + vec2(19.3, 11.7);
    w *= 0.5;
  }
  return s;
}

float longFiber(vec2 p, float ang) {
  float c = cos(ang);
  float s = sin(ang);
  vec2 q = vec2(c * p.x + s * p.y, -s * p.x + c * p.y);
  return smoothstep(0.77, 0.95, vnoise(vec2(q.x * 0.017, q.y * 0.88)));
}

// 世界锚定宣纸表面：双尺度云斑 + 三向纤维 + 细微纸浆杂质点
vec3 sampleXuanPaper(vec2 p, float zoom) {
  float fine = clamp(zoom * 1.15, 0.0, 1.0);
  float cloudLo = fbm(p * 0.0026) - 0.5;
  float cloudHi = fbm(p * 0.0105 + vec2(4.2, -2.7)) - 0.5;
  float fib = longFiber(p, 0.34)
            + longFiber(p + vec2(83.0, 29.0), 2.07) * 0.82
            + longFiber(p * 1.65 + vec2(14.0, 51.0), 1.19) * 0.58;
  float grain = vnoise(p * 0.86) - 0.5;
  float pulp = smoothstep(0.68, 0.91, vnoise(p * 0.048 + vec2(7.1, 13.4)));

  vec3 col = uPaperCol * (1.0 + cloudLo * 0.075 + cloudHi * 0.032 * fine + grain * 0.034 * fine);
  col += vec3(0.020, 0.017, 0.012) * fib * fine;
  col -= vec3(0.014, 0.016, 0.020) * pulp * fine;
  return clamp(col, 0.0, 1.0);
}

const vec2 POISSON12[12] = vec2[](
  vec2(-0.326, -0.406), vec2(-0.840, -0.074), vec2(-0.696,  0.457),
  vec2(-0.203,  0.621), vec2( 0.962, -0.195), vec2( 0.473, -0.480),
  vec2( 0.519,  0.767), vec2( 0.185, -0.893), vec2( 0.507,  0.064),
  vec2( 0.896,  0.412), vec2(-0.322, -0.933), vec2(-0.792, -0.598)
);

// 墨分五色：淡墨清冷青灰 -> 浓墨微暖玄黑
vec3 inkTone(float d) {
  return mix(vec3(0.49, 0.53, 0.56), vec3(0.070, 0.064, 0.058), smoothstep(0.0, 0.86, d));
}

void main() {
  vec2 fc = vec2(gl_FragCoord.x, uRes.y - gl_FragCoord.y);
  vec2 p = (fc - uRes * 0.5) / max(0.15, uPaper.z) + uPaper.xy;

  // 1) 湿墨层毛细扩散 + 积墨水痕
  float R = uBleed * (1.0 + uBeatKick * 0.45);
  vec2 disp = vec2(fbm(p * 0.0115), fbm(p * 0.0115 + vec2(31.7, 14.2))) - 0.5;
  vec2 feather = vec2(vnoise(p * 0.21 + uBoil * 0.07), vnoise(p * 0.21 + vec2(8.3, 4.1) + uBoil * 0.07)) - 0.5;
  vec2 q = fc + disp * R * 1.05 + feather * R * 0.32;

  float innerSum = 0.0;
  float outerSum = 0.0;
  for (int i = 0; i < 12; i++) {
    vec2 o1 = clamp(q + POISSON12[i] * R * 0.52, vec2(0.0), uRes);
    vec2 o2 = clamp(q + POISSON12[i] * R * 1.38, vec2(0.0), uRes);
    innerSum += texture(uWet, o1 / uRes).a;
    outerSum += texture(uWet, o2 / uRes).a;
  }
  float a = innerSum / 12.0;
  float b = outerSum / 12.0;
  float s0 = texture(uWet, clamp(q, vec2(0.0), uRes) / uRes).a;
  float edge = max(0.0, a - b); // 核心物理：积墨水痕

  float g1 = vnoise(p * 0.34);
  float g2 = fbm(p * 0.058);
  float wetDensity = mix(s0, a, 0.70) * (0.86 + 0.22 * g2) + edge * uRim * (0.82 + 0.48 * g1) + b * 0.11;
  wetDensity = clamp(wetDensity, 0.0, 1.0);

  // 2) 干笔飞白层：纤维抖动 + 宣纸凹凸纸齿啃蚀
  vec2 dryJit = (vec2(vnoise(p * 0.68 + uBoil * 0.13), vnoise(p * 0.68 + vec2(5.7, 9.2) + uBoil * 0.13)) - 0.5) * 1.7;
  float dryRaw = texture(uDry, clamp(fc + dryJit, vec2(0.0), uRes) / uRes).a;
  float tooth = smoothstep(0.60, 0.89, vnoise(p * 0.54 + vec2(3.1, 1.9))) * 0.48;
  float dryDensity = clamp(dryRaw * (1.0 - tooth * (1.0 - dryRaw * 0.55)), 0.0, 1.0);

  float inkD = clamp(1.0 - (1.0 - wetDensity) * (1.0 - dryDensity), 0.0, 1.0);

  // 3) 朱砂印泥 / 设色层：受纸纹凹凸影响呈不均匀压印渗透
  vec4 sealSample = texture(uSeal, fc / uRes);
  float sealAbsorb = 0.75 + 0.25 * smoothstep(0.20, 0.48, vnoise(p * 0.78 + vec2(11.3, 6.1)));
  float sealA = clamp(sealSample.a * sealAbsorb, 0.0, 1.0);

  // 可选字幕层
  vec4 subSample = uHasSubs > 0.5 ? texture(uSubs, fc / uRes) : vec4(0.0);

  // 4) 径向 fBM 墨韵溶切转场（原生媒介转场）
  float bloomMask = 0.0;
  float bloomFront = 0.0;
  if (uTrans.w > 0.5) {
    float maxR = length(uRes) * 0.85;
    float curR = uTrans.z * maxR;
    float dCenter = length(fc - uTrans.xy);
    float nField = fbm(p * 0.0032 + vec2(2.4, 5.1)) * 0.62 + fbm(p * 0.011 + vec2(9.7, 1.3)) * 0.24;
    float warped = dCenter * (0.68 + nField);
    bloomMask = 1.0 - smoothstep(curR * 0.88, curR + 1.0, warped);
    bloomFront = exp(-pow((warped - curR * 0.94) / (curR * 0.055 + 16.0), 2.0))
               * smoothstep(0.02, 0.12, uTrans.z) * (1.0 - smoothstep(0.88, 0.99, uTrans.z));
  }

  if (uOverlay > 0.5) {
    // 透明叠层模式：背景严格 Alpha=0，仅显影物理墨迹、水痕、飞白与朱砂印泥
    vec3 inkRgb = inkTone(inkD);
    float totalA = 1.0 - (1.0 - inkD) * (1.0 - sealA);
    vec3 outRgb = inkRgb;
    if (totalA > 1e-4) {
      outRgb = mix(inkRgb, sealSample.rgb, sealA / totalA);
    }
    if (bloomFront > 0.02) {
      float bfA = clamp(bloomFront * 0.65, 0.0, 1.0);
      outRgb = mix(outRgb, vec3(0.08, 0.075, 0.07), bfA);
      totalA = max(totalA, bfA);
    }
    if (subSample.a > 1e-3) {
      outRgb = mix(outRgb, subSample.rgb, subSample.a);
      totalA = max(totalA, subSample.a);
    }
    totalA = clamp(totalA, 0.0, 1.0);
    // 严格清零极弱噪声底，确保透明区 Alpha === 0
    if (totalA < 0.004) {
      o = vec4(0.0);
    } else {
      o = vec4(clamp(outRgb, 0.0, 1.0) * totalA, totalA);
    }
    return;
  }

  // 全屏成片模式：宣纸底 + 墨迹正片叠底 + 朱砂渗透 + 墨韵转场水线 + 古纸温润暗角
  vec3 paperCol = sampleXuanPaper(p, uPaper.z);
  vec3 col = paperCol * mix(vec3(1.0), inkTone(inkD), clamp(inkD * 1.06, 0.0, 1.0));
  col = mix(col, sealSample.rgb * (paperCol / max(uPaperCol, vec3(0.01))), sealA);

  if (uTrans.w > 0.5) {
    // 墨韵前沿积墨环带 + 过渡淡墨遮罩
    vec3 washTarget = mix(paperCol * 0.95, inkTone(0.72), 0.16);
    col = mix(col, washTarget, bloomMask * 0.42);
    col *= 1.0 - bloomFront * 0.52;
  }

  if (subSample.a > 1e-3) {
    col = mix(col, subSample.rgb, subSample.a);
  }

  // 四角温润宣纸暗角
  vec2 ndc = (fc / uRes) - 0.5;
  col *= 1.0 - 0.20 * dot(ndc * vec2(1.0, 0.9), ndc * vec2(1.0, 0.9)) * 1.25;
  col = mix(col, col * vec3(1.015, 0.992, 0.955), 0.38);

  o = vec4(clamp(col, 0.0, 1.0), 1.0);
}`;

  function createInkWashCompositor(canvas, opts, meta) {
    const util = NS.Compositors._util;
    const cfg = opts || {};
    const W = Math.max(2, Math.round(canvas.width || cfg.width || 1080));
    const H = Math.max(2, Math.round(canvas.height || cfg.height || 1920));
    if (canvas.width !== W) canvas.width = W;
    if (canvas.height !== H) canvas.height = H;

    const layers = util.buildLayerBundle(W, H, ["wet", "dry", "seal"], "wet", "seal");
    const paperCol = util.hexToRgb01(cfg.paperColor || meta.palette.paper);

    let initialized = false;
    let gl = null;
    let ctx2d = null;
    let prog = null;
    let tri = null;
    let texWet = null;
    let texDry = null;
    let texSeal = null;
    let texSubs = null;
    let U = {};
    let fallbackTile = null;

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

    function buildFallbackPaperTile() {
      const tile = document.createElement("canvas");
      tile.width = 256;
      tile.height = 256;
      const g = tile.getContext("2d");
      g.fillStyle = meta.palette.paper;
      g.fillRect(0, 0, 256, 256);
      // 确定性宣纸纤维微纹
      let s = 9187;
      const rnd = function () {
        s = (s * 1664525 + 1013904223) >>> 0;
        return s / 4294967296;
      };
      for (let i = 0; i < 420; i++) {
        const x = rnd() * 256;
        const y = rnd() * 256;
        const len = 8 + rnd() * 26;
        const ang = (i % 3) * 1.04 + (rnd() - 0.5) * 0.2;
        g.strokeStyle = i % 5 === 0 ? "rgba(110,98,82,0.06)" : "rgba(255,250,240,0.22)";
        g.lineWidth = 0.8;
        g.beginPath();
        g.moveTo(x, y);
        g.lineTo(x + Math.cos(ang) * len, y + Math.sin(ang) * len);
        g.stroke();
      }
      return tile;
    }

    function init() {
      if (initialized) return { backend: inst.backend, width: canvas.width, height: canvas.height };
      gl = util.acquireWebGL2(canvas, cfg);
      if (gl) {
        try {
          prog = util.compileProgram(gl, util.FULLSCREEN_VS, INK_FS);
          tri = util.createFullscreenTriangle(gl);
          texWet = util.createTexture2D(gl, 0, 0, true);
          texDry = util.createTexture2D(gl, 0, 0, true);
          texSeal = util.createTexture2D(gl, 0, 0, true);
          texSubs = util.createTexture2D(gl, 0, 0, true);
          const names = [
            "uWet", "uDry", "uSeal", "uSubs", "uRes", "uPaper", "uPaperCol",
            "uBleed", "uRim", "uBoil", "uOverlay", "uHasSubs", "uTrans", "uBeatKick",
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
      fallbackTile = buildFallbackPaperTile();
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
        const pat = ctx2d.createPattern(fallbackTile, "repeat");
        if (pat) {
          ctx2d.save();
          ctx2d.translate((-pCoords[0]) % 256, (-pCoords[1]) % 256);
          ctx2d.fillStyle = pat;
          ctx2d.fillRect(-256, -256, w + 512, h + 512);
          ctx2d.restore();
        }
      }

      // 湿墨柔和渗化 + 干笔 + 朱砂
      ctx2d.save();
      ctx2d.filter = "blur(2px)";
      ctx2d.globalAlpha = 0.55;
      ctx2d.drawImage(layers.wet, 0, 0);
      ctx2d.restore();

      ctx2d.drawImage(layers.wet, 0, 0);
      ctx2d.drawImage(layers.dry, 0, 0);
      ctx2d.globalCompositeOperation = overlayAlpha ? "source-over" : "multiply";
      ctx2d.drawImage(layers.seal, 0, 0);
      ctx2d.globalCompositeOperation = "source-over";

      if (trans.active) {
        const rad = trans.progress * Math.hypot(w, h) * 0.7;
        ctx2d.strokeStyle = "rgba(28,25,22,0.45)";
        ctx2d.lineWidth = 14;
        ctx2d.beginPath();
        ctx2d.arc(trans.cx, trans.cy, rad, 0, Math.PI * 2);
        ctx2d.stroke();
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
          if (!fallbackTile) fallbackTile = buildFallbackPaperTile();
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
      util.uploadCanvasTexture(gl, 0, texWet, layers.wet, false);
      util.uploadCanvasTexture(gl, 1, texDry, layers.dry, false);
      util.uploadCanvasTexture(gl, 2, texSeal, layers.seal, false);
      if (optsRun.subsCanvas) {
        util.uploadCanvasTexture(gl, 3, texSubs, optsRun.subsCanvas, false);
      }

      gl.uniform1i(U.uWet, 0);
      gl.uniform1i(U.uDry, 1);
      gl.uniform1i(U.uSeal, 2);
      gl.uniform1i(U.uSubs, 3);
      gl.uniform2f(U.uRes, w, h);
      gl.uniform3f(U.uPaper, pCoords[0], pCoords[1], pCoords[2]);
      gl.uniform3f(U.uPaperCol, paperCol[0], paperCol[1], paperCol[2]);
      gl.uniform1f(U.uBleed, Number(optsRun.bleed !== undefined ? optsRun.bleed : cfg.bleed || 6.5));
      gl.uniform1f(U.uRim, Number(optsRun.rim !== undefined ? optsRun.rim : cfg.rim || 0.92));
      gl.uniform1f(U.uBoil, boil);
      gl.uniform1f(U.uOverlay, overlayAlpha ? 1.0 : 0.0);
      gl.uniform1f(U.uHasSubs, optsRun.subsCanvas ? 1.0 : 0.0);
      gl.uniform4f(U.uTrans, trans.cx, trans.cy, trans.progress, trans.active ? 1.0 : 0.0);
      gl.uniform1f(U.uBeatKick, beatKick);

      gl.bindVertexArray(tri.vao);
      gl.drawArrays(gl.TRIANGLES, 0, 3);
      gl.bindVertexArray(null);
    }

    function dispose() {
      if (gl) {
        if (texWet) gl.deleteTexture(texWet);
        if (texDry) gl.deleteTexture(texDry);
        if (texSeal) gl.deleteTexture(texSeal);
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
    NS.Compositors.registerCompositor(META, createInkWashCompositor);
  } else {
    NS._compositorPending = NS._compositorPending || [];
    NS._compositorPending.push({ meta: META, factory: createInkWashCompositor });
  }

  return { meta: META, create: createInkWashCompositor };
});
