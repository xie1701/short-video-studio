/* compositors/archive_lighttable.js — 背光档案灯箱物理合成器 (WebGL2 + Canvas2D 降级)
 * 物理特性：5200K 暖白背光乳白玻璃灯箱质感（世界锚定细微刻度与磨砂玻璃纹理）、柔边温润暗角、
 * 实体档案卡片与幻灯片在灯箱表面的柔边投影、胶片微粒质感、幻灯片框物理推进转场、支持透明叠层模式。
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
    id: "archive_lighttable",
    name_cn: "档案灯箱",
    surface_tone: "light",
    default_cadence_fps: 30,
    sound_family: "archive_lighttable",
    native_transition: "slide_advance",
    palette: {
      surface: "#f3efe6",
      warmGlow: "#fffdf6",
      frame: "#232528",
      ink: "#1b1d20",
      accent: "#c84b31",
    },
  };

  const LIGHTTABLE_FS = `#version 300 es
precision highp float;

uniform sampler2D uSlide;
uniform sampler2D uAccent;
uniform sampler2D uSubs;
uniform vec2 uRes;
uniform vec3 uPaper;      // 世界锚定灯箱台面坐标 (ox, oy, zoom)
uniform vec3 uSurfaceCol;
uniform vec3 uGlowCol;
uniform vec3 uFrameCol;
uniform float uTime;
uniform float uBeatKick;
uniform float uOverlay;
uniform float uHasSubs;
uniform vec2 uTrans;      // (progress 0..1, active)

out vec4 o;

float hash21(vec2 p) {
  p = fract(p * vec2(127.1, 311.7));
  p += dot(p, p + 41.23);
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
  for (int i = 0; i < 3; i++) {
    s += w * vnoise(p);
    p = p * 2.03 + vec2(9.1, 17.4);
    w *= 0.5;
  }
  return s;
}

// 9-tap 柔和物理投影采样（幻灯片/档案卡悬于乳白灯箱玻璃之上）
float sampleSoftShadow(sampler2D tex, vec2 fc, vec2 offsetPx, float radiusPx) {
  vec2 base = fc - offsetPx;
  float sum = 0.0;
  sum += texture(tex, clamp(base, vec2(0.0), uRes) / uRes).a * 0.24;
  sum += texture(tex, clamp(base + vec2( radiusPx,  0.0), vec2(0.0), uRes) / uRes).a * 0.11;
  sum += texture(tex, clamp(base + vec2(-radiusPx,  0.0), vec2(0.0), uRes) / uRes).a * 0.11;
  sum += texture(tex, clamp(base + vec2( 0.0,  radiusPx), vec2(0.0), uRes) / uRes).a * 0.11;
  sum += texture(tex, clamp(base + vec2( 0.0, -radiusPx), vec2(0.0), uRes) / uRes).a * 0.11;
  sum += texture(tex, clamp(base + vec2( radiusPx,  radiusPx) * 0.72, vec2(0.0), uRes) / uRes).a * 0.08;
  sum += texture(tex, clamp(base + vec2(-radiusPx,  radiusPx) * 0.72, vec2(0.0), uRes) / uRes).a * 0.08;
  sum += texture(tex, clamp(base + vec2( radiusPx, -radiusPx) * 0.72, vec2(0.0), uRes) / uRes).a * 0.08;
  sum += texture(tex, clamp(base + vec2(-radiusPx, -radiusPx) * 0.72, vec2(0.0), uRes) / uRes).a * 0.08;
  return clamp(sum, 0.0, 1.0);
}

void main() {
  vec2 fc = vec2(gl_FragCoord.x, uRes.y - gl_FragCoord.y);
  vec2 wp = (fc - uRes * 0.5) / max(0.15, uPaper.z) + uPaper.xy;
  vec2 uv = fc / uRes;

  // 胶片微粒（极克制银盐质感）
  float frameIdx = floor(uTime * 24.0);
  float filmGrain = (hash21(fc * 0.55 + vec2(frameIdx * 13.7, frameIdx * 7.3)) - 0.5) * 0.028;

  // 幻灯片框投影物理推进转场（slide_advance）
  float slideShiftX = 0.0;
  float frameBar = 0.0;
  float frameBarShadow = 0.0;
  float lampDip = 1.0;
  if (uTrans.y > 0.5) {
    float p = uTrans.x;
    float barX = mix(-140.0, uRes.x + 140.0, p);
    float distBar = abs(fc.x - barX);
    frameBar = 1.0 - smoothstep(42.0, 48.0, distBar);
    frameBarShadow = exp(-pow(max(0.0, distBar - 44.0) / 34.0, 2.0)) * 0.42;
    // 卡匣过轨瞬间微幅位移 + 背光遮挡微压暗
    slideShiftX = sin(p * 3.14159265) * 18.0;
    lampDip = 1.0 - sin(p * 3.14159265) * 0.07;
  }

  vec2 sfc = fc + vec2(slideShiftX, 0.0);
  vec2 suv = clamp(sfc, vec2(0.0), uRes) / uRes;

  vec4 slideC = texture(uSlide, suv);
  vec4 accC = texture(uAccent, suv);

  // 实体投射阴影：向右下方偏移 (10, 14) px
  float shSlide = sampleSoftShadow(uSlide, sfc, vec2(10.0, 14.0), 11.0);
  float shAcc = sampleSoftShadow(uAccent, sfc, vec2(4.0, 6.0), 5.0);
  float dropShadow = clamp(max(shSlide * 0.28, shAcc * 0.16), 0.0, 0.36);

  // 胶片反转片透光润色
  vec3 slideRgb = slideC.rgb * (1.02 + uBeatKick * 0.06) + filmGrain * 0.8;
  vec3 accRgb = accC.rgb + filmGrain * 0.5;

  vec4 subSample = uHasSubs > 0.5 ? texture(uSubs, uv) : vec4(0.0);

  if (uOverlay > 0.5) {
    // 透明叠层模式：背景严格透明，仅显影带柔和实体投影的档案卡片、标注与幻灯片滑轨框
    float shadowOnlyA = dropShadow * (1.0 - slideC.a);
    float contentA = clamp(1.0 - (1.0 - slideC.a) * (1.0 - accC.a), 0.0, 1.0);
    float barA = clamp(frameBar + frameBarShadow * (1.0 - frameBar), 0.0, 1.0);
    float totalA = clamp(1.0 - (1.0 - contentA) * (1.0 - shadowOnlyA) * (1.0 - barA), 0.0, 1.0);

    vec3 outRgb = vec3(0.09, 0.08, 0.07);
    if (contentA > 1e-4) {
      vec3 cMix = mix(slideRgb, accRgb, accC.a / max(contentA, 1e-4));
      outRgb = mix(outRgb, cMix, contentA / max(totalA, 1e-4));
    }
    if (frameBar > 0.01) {
      outRgb = mix(outRgb, uFrameCol, frameBar);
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

  // 全屏成片模式：暖白磨砂灯箱背光玻璃 + 灯管漫射温润暗角 + 世界锚定定位标尺
  vec2 ndc = uv - 0.5;
  float r2 = dot(ndc * vec2(1.05, 0.92), ndc * vec2(1.05, 0.92));
  // 背光中心最亮偏 5200K 暖白，四周柔润衰减
  vec3 glass = mix(uGlowCol, uSurfaceCol, smoothstep(0.0, 0.55, r2));
  float frosted = (fbm(wp * 0.018) - 0.5) * 0.025 + (vnoise(wp * 0.65) - 0.5) * 0.018;
  glass *= (1.0 + frosted) * lampDip * (1.0 + uBeatKick * 0.03);

  // 世界锚定灯箱极淡定位刻线（每 160px）
  vec2 cell = abs(fract(wp / 160.0 - 0.5) - 0.5) * 160.0;
  float tickLine = (1.0 - smoothstep(0.4, 1.1, min(cell.x, cell.y))) * 0.045;
  float cropMark = ((1.0 - smoothstep(0.5, 1.2, cell.y)) * (1.0 - smoothstep(7.0, 9.0, cell.x))
                  + (1.0 - smoothstep(0.5, 1.2, cell.x)) * (1.0 - smoothstep(7.0, 9.0, cell.y))) * 0.08;
  glass = mix(glass, vec3(0.46, 0.44, 0.40), clamp(tickLine + cropMark, 0.0, 0.14));

  // 四角温润暗角（灯箱边框遮光衰减）
  glass *= 1.0 - smoothstep(0.18, 0.85, r2) * 0.16;

  // 叠合柔边投影 -> 幻灯片内容 -> 红笔批注 -> 幻灯框推轨转场
  vec3 col = glass * (1.0 - dropShadow * (1.0 - slideC.a));
  col = mix(col, slideRgb, slideC.a);
  col = mix(col, accRgb, accC.a);

  if (uTrans.y > 0.5) {
    col *= 1.0 - frameBarShadow;
    // 幻灯片硬质塑料框带轻微内缘高光
    float p = uTrans.x;
    float barX = mix(-140.0, uRes.x + 140.0, p);
    float bevel = exp(-pow((abs(fc.x - barX) - 43.0) / 2.2, 2.0)) * 0.14;
    col = mix(col, uFrameCol + vec3(bevel), frameBar);
  }

  col += filmGrain;

  if (subSample.a > 1e-3) {
    col = mix(col, subSample.rgb, subSample.a);
  }

  o = vec4(clamp(col, 0.0, 1.0), 1.0);
}`;

  function createArchiveLighttableCompositor(canvas, opts, meta) {
    const util = NS.Compositors._util;
    const cfg = opts || {};
    const W = Math.max(2, Math.round(canvas.width || cfg.width || 1080));
    const H = Math.max(2, Math.round(canvas.height || cfg.height || 1920));
    if (canvas.width !== W) canvas.width = W;
    if (canvas.height !== H) canvas.height = H;

    const layers = util.buildLayerBundle(W, H, ["slide", "accent"], "slide", "accent");
    const surfaceCol = util.hexToRgb01(cfg.surfaceColor || meta.palette.surface);
    const glowCol = util.hexToRgb01(cfg.glowColor || meta.palette.warmGlow);
    const frameCol = util.hexToRgb01(cfg.frameColor || meta.palette.frame);

    let initialized = false;
    let gl = null;
    let ctx2d = null;
    let prog = null;
    let tri = null;
    let texSlide = null;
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
          prog = util.compileProgram(gl, util.FULLSCREEN_VS, LIGHTTABLE_FS);
          tri = util.createFullscreenTriangle(gl);
          texSlide = util.createTexture2D(gl, 0, 0, true);
          texAccent = util.createTexture2D(gl, 0, 0, true);
          texSubs = util.createTexture2D(gl, 0, 0, true);
          const names = [
            "uSlide", "uAccent", "uSubs", "uRes", "uPaper",
            "uSurfaceCol", "uGlowCol", "uFrameCol", "uTime",
            "uBeatKick", "uOverlay", "uHasSubs", "uTrans",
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
        const grd = ctx2d.createRadialGradient(w * 0.5, h * 0.48, w * 0.1, w * 0.5, h * 0.5, Math.max(w, h) * 0.72);
        grd.addColorStop(0, meta.palette.warmGlow);
        grd.addColorStop(1, meta.palette.surface);
        ctx2d.fillStyle = grd;
        ctx2d.fillRect(0, 0, w, h);
      }

      ctx2d.save();
      ctx2d.shadowColor = "rgba(25,22,18,0.22)";
      ctx2d.shadowBlur = 18;
      ctx2d.shadowOffsetX = 10;
      ctx2d.shadowOffsetY = 14;
      ctx2d.drawImage(layers.slide, 0, 0);
      ctx2d.restore();

      ctx2d.drawImage(layers.accent, 0, 0);

      if (trans.active) {
        const bx = -120 + trans.progress * (w + 240);
        ctx2d.fillStyle = meta.palette.frame;
        ctx2d.fillRect(bx - 42, 0, 84, h);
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
      util.uploadCanvasTexture(gl, 0, texSlide, layers.slide, false);
      util.uploadCanvasTexture(gl, 1, texAccent, layers.accent, false);
      if (optsRun.subsCanvas) {
        util.uploadCanvasTexture(gl, 2, texSubs, optsRun.subsCanvas, false);
      }

      gl.uniform1i(U.uSlide, 0);
      gl.uniform1i(U.uAccent, 1);
      gl.uniform1i(U.uSubs, 2);
      gl.uniform2f(U.uRes, w, h);
      gl.uniform3f(U.uPaper, pCoords[0], pCoords[1], pCoords[2]);
      gl.uniform3f(U.uSurfaceCol, surfaceCol[0], surfaceCol[1], surfaceCol[2]);
      gl.uniform3f(U.uGlowCol, glowCol[0], glowCol[1], glowCol[2]);
      gl.uniform3f(U.uFrameCol, frameCol[0], frameCol[1], frameCol[2]);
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
        if (texSlide) gl.deleteTexture(texSlide);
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
    NS.Compositors.registerCompositor(META, createArchiveLighttableCompositor);
  } else {
    NS._compositorPending = NS._compositorPending || [];
    NS._compositorPending.push({ meta: META, factory: createArchiveLighttableCompositor });
  }

  return { meta: META, create: createArchiveLighttableCompositor };
});
