/* compositors/registry.js — 6 套物理材质合成器统一注册表、元信息目录与 WebGL2/Canvas2D 底层辅助
 * 挂载：window.OpuscarRuntime.Compositors
 */
(function (root, factory) {
  const api = factory(root);
  if (typeof module === "object" && module && module.exports) {
    module.exports = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : window, function (root) {
  "use strict";

  const NS = (root.OpuscarRuntime = root.OpuscarRuntime || {});

  const COMPOSITOR_IDS = [
    "ink_wash_paper",
    "risograph_print",
    "blueprint_draft",
    "archive_lighttable",
    "watercolor_journal",
    "crt_phosphor",
  ];

  // 内置 6 套物理材质静态元信息（确保即使仅加载 registry.js 也能查询完整目录）
  const STATIC_META = {
    ink_wash_paper: {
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
    },
    risograph_print: {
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
    },
    blueprint_draft: {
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
    },
    archive_lighttable: {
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
    },
    watercolor_journal: {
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
    },
    crt_phosphor: {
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
    },
  };

  const registryMap = new Map();

  function cloneMeta(meta) {
    if (!meta) return null;
    return {
      id: meta.id,
      name_cn: meta.name_cn,
      surface_tone: meta.surface_tone,
      default_cadence_fps: meta.default_cadence_fps,
      sound_family: meta.sound_family,
      native_transition: meta.native_transition,
      palette: Object.assign({}, meta.palette || {}),
    };
  }

  // ── 共享 WebGL2 / Canvas2D 底层基础设施 ─────────────────────────────

  const FULLSCREEN_VS = `#version 300 es
in vec2 aPos;
out vec2 vUv;
void main() {
  vUv = aPos * 0.5 + 0.5;
  gl_Position = vec4(aPos, 0.0, 1.0);
}`;

  function hexToRgb01(hex) {
    let s = String(hex || "#ffffff").replace("#", "").trim();
    if (s.length === 3) {
      s = s[0] + s[0] + s[1] + s[1] + s[2] + s[2];
    }
    const n = parseInt(s, 16);
    if (!Number.isFinite(n)) return [1, 1, 1];
    return [((n >> 16) & 255) / 255, ((n >> 8) & 255) / 255, (n & 255) / 255];
  }

  function clamp(v, lo, hi) {
    return Math.max(lo, Math.min(hi, v));
  }

  function createOffscreenCanvas(w, h) {
    const cv = document.createElement("canvas");
    cv.width = Math.max(1, Math.round(w));
    cv.height = Math.max(1, Math.round(h));
    const ctx = cv.getContext("2d");
    return { canvas: cv, ctx: ctx };
  }

  /**
   * 构造规范离屏图层集合：
   * 返回的对象同时暴露具名 canvas（如 wet/dry/seal）、通用别名（main/accent）、ctx 映射及 clear()。
   */
  function buildLayerBundle(w, h, names, mainName, accentName) {
    const bundle = {
      width: Math.max(1, Math.round(w)),
      height: Math.max(1, Math.round(h)),
      ctx: {},
      _list: [],
    };
    for (let i = 0; i < names.length; i++) {
      const name = names[i];
      const pair = createOffscreenCanvas(bundle.width, bundle.height);
      bundle[name] = pair.canvas;
      bundle.ctx[name] = pair.ctx;
      bundle._list.push({ name: name, canvas: pair.canvas, ctx: pair.ctx });
    }
    if (mainName && bundle[mainName]) {
      bundle.main = bundle[mainName];
      bundle.ctx.main = bundle.ctx[mainName];
    }
    if (accentName && bundle[accentName]) {
      bundle.accent = bundle[accentName];
      bundle.ctx.accent = bundle.ctx[accentName];
    }
    bundle.clear = function clearAllLayers() {
      for (let i = 0; i < bundle._list.length; i++) {
        const item = bundle._list[i];
        item.ctx.setTransform(1, 0, 0, 1, 0, 0);
        item.ctx.globalAlpha = 1;
        item.ctx.globalCompositeOperation = "source-over";
        item.ctx.clearRect(0, 0, item.canvas.width, item.canvas.height);
      }
    };
    bundle.resize = function resizeAllLayers(nw, nh) {
      const rw = Math.max(1, Math.round(nw));
      const rh = Math.max(1, Math.round(nh));
      if (rw === bundle.width && rh === bundle.height) return;
      bundle.width = rw;
      bundle.height = rh;
      for (let i = 0; i < bundle._list.length; i++) {
        bundle._list[i].canvas.width = rw;
        bundle._list[i].canvas.height = rh;
      }
    };
    return bundle;
  }

  function acquireWebGL2(canvas, opts) {
    if (!canvas || (opts && opts.forceBackend === "canvas2d")) return null;
    try {
      const gl = canvas.getContext("webgl2", {
        alpha: true,
        premultipliedAlpha: true,
        preserveDrawingBuffer: true,
        antialias: false,
        depth: false,
        stencil: false,
        powerPreference: "high-performance",
      });
      if (!gl || gl.isContextLost()) return null;
      return gl;
    } catch (_) {
      return null;
    }
  }

  function compileShader(gl, type, src) {
    const sh = gl.createShader(type);
    gl.shaderSource(sh, src);
    gl.compileShader(sh);
    if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
      const log = gl.getShaderInfoLog(sh) || "unknown shader compile error";
      gl.deleteShader(sh);
      throw new Error("WebGL2 shader compile failed: " + log);
    }
    return sh;
  }

  function compileProgram(gl, vsSrc, fsSrc) {
    const vs = compileShader(gl, gl.VERTEX_SHADER, vsSrc);
    const fs = compileShader(gl, gl.FRAGMENT_SHADER, fsSrc);
    const prog = gl.createProgram();
    gl.attachShader(prog, vs);
    gl.attachShader(prog, fs);
    gl.bindAttribLocation(prog, 0, "aPos");
    gl.linkProgram(prog);
    gl.deleteShader(vs);
    gl.deleteShader(fs);
    if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) {
      const log = gl.getProgramInfoLog(prog) || "unknown program link error";
      gl.deleteProgram(prog);
      throw new Error("WebGL2 program link failed: " + log);
    }
    return prog;
  }

  function createFullscreenTriangle(gl) {
    const vao = gl.createVertexArray();
    gl.bindVertexArray(vao);
    const buf = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, buf);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 3, -1, -1, 3]), gl.STATIC_DRAW);
    gl.enableVertexAttribArray(0);
    gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 0, 0);
    gl.bindVertexArray(null);
    return { vao: vao, buf: buf };
  }

  function createTexture2D(gl, w, h, linear) {
    const tex = gl.createTexture();
    gl.bindTexture(gl.TEXTURE_2D, tex);
    const filt = linear === false ? gl.NEAREST : gl.LINEAR;
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, filt);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, filt);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
    if (w && h) {
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA8, w, h, 0, gl.RGBA, gl.UNSIGNED_BYTE, null);
    } else {
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA8, 1, 1, 0, gl.RGBA, gl.UNSIGNED_BYTE, new Uint8Array([0, 0, 0, 0]));
    }
    return tex;
  }

  function uploadCanvasTexture(gl, unit, tex, srcCanvas, flipY) {
    gl.activeTexture(gl.TEXTURE0 + unit);
    gl.bindTexture(gl.TEXTURE_2D, tex);
    gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, Boolean(flipY));
    gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, false);
    gl.pixelStorei(gl.UNPACK_COLORSPACE_CONVERSION_WEBGL, gl.NONE);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, srcCanvas);
  }

  function createFBO(gl, w, h) {
    const rw = Math.max(1, Math.round(w));
    const rh = Math.max(1, Math.round(h));
    const tex = createTexture2D(gl, rw, rh, true);
    const fbo = gl.createFramebuffer();
    gl.bindFramebuffer(gl.FRAMEBUFFER, fbo);
    gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, tex, 0);
    gl.bindFramebuffer(gl.FRAMEBUFFER, null);
    return { tex: tex, fbo: fbo, w: rw, h: rh };
  }

  function resolvePaperCoords(camera, t, factor) {
    const f = factor === undefined ? 0.5 : factor;
    if (!camera) return [0, 0, 1];
    if (typeof camera.paperCoords === "function") {
      const arr = camera.paperCoords(t, f);
      return [Number(arr[0]) || 0, Number(arr[1]) || 0, Math.max(0.15, Number(arr[2]) || 1)];
    }
    if (Array.isArray(camera) && camera.length >= 3) {
      return [Number(camera[0]) || 0, Number(camera[1]) || 0, Math.max(0.15, Number(camera[2]) || 1)];
    }
    if (typeof camera.stateAt === "function") {
      const st = camera.stateAt(t);
      return [st.x * f, st.y * f, Math.max(0.15, 1 + (st.zoom - 1) * f)];
    }
    return [
      (Number(camera.x) || 0) * f,
      (Number(camera.y) || 0) * f,
      Math.max(0.15, 1 + ((Number(camera.zoom) || 1) - 1) * f),
    ];
  }

  function resolveTransition(transition, w, h, defaultType) {
    if (!transition) {
      return { progress: 0, type: defaultType || "none", cx: w * 0.5, cy: h * 0.5, active: false };
    }
    const p = clamp(Number(transition.progress) || 0, 0, 1);
    return {
      progress: p,
      type: String(transition.type || defaultType || "default"),
      cx: transition.cx !== undefined ? Number(transition.cx) : w * 0.5,
      cy: transition.cy !== undefined ? Number(transition.cy) : h * 0.5,
      active: p > 1e-4,
    };
  }

  // ── 注册与工厂 API ─────────────────────────────────────────────────

  function registerCompositor(meta, factoryFn) {
    if (!meta || !meta.id || typeof factoryFn !== "function") {
      throw new Error("registerCompositor requires { id, ... } metadata and a factory function");
    }
    const mergedMeta = Object.assign({}, STATIC_META[meta.id] || {}, meta);
    registryMap.set(meta.id, { meta: mergedMeta, factory: factoryFn });
  }

  function getCompositorMeta(id) {
    const key = String(id || "").trim();
    const rec = registryMap.get(key);
    if (rec) return cloneMeta(rec.meta);
    if (STATIC_META[key]) return cloneMeta(STATIC_META[key]);
    return null;
  }

  function listCompositors() {
    return COMPOSITOR_IDS.map(function (id) {
      return getCompositorMeta(id);
    });
  }

  function createCompositor(id, canvas, opts) {
    const key = String(id || "").trim();
    const rec = registryMap.get(key);
    if (!rec) {
      throw new Error(
        "Unknown or unloaded compositor: '" + key + "'. Available: " + COMPOSITOR_IDS.join(", ")
      );
    }
    return rec.factory(canvas, opts || {}, cloneMeta(rec.meta));
  }

  const Util = {
    FULLSCREEN_VS: FULLSCREEN_VS,
    hexToRgb01: hexToRgb01,
    clamp: clamp,
    createOffscreenCanvas: createOffscreenCanvas,
    buildLayerBundle: buildLayerBundle,
    acquireWebGL2: acquireWebGL2,
    compileProgram: compileProgram,
    createFullscreenTriangle: createFullscreenTriangle,
    createTexture2D: createTexture2D,
    uploadCanvasTexture: uploadCanvasTexture,
    createFBO: createFBO,
    resolvePaperCoords: resolvePaperCoords,
    resolveTransition: resolveTransition,
  };

  const Compositors = {
    COMPOSITOR_IDS: COMPOSITOR_IDS.slice(),
    registerCompositor: registerCompositor,
    getCompositorMeta: getCompositorMeta,
    listCompositors: listCompositors,
    createCompositor: createCompositor,
    _util: Util,
  };

  NS.Compositors = Compositors;

  // 吸纳在 registry.js 之前加载并挂起的合成器注册项
  if (Array.isArray(NS._compositorPending)) {
    for (let i = 0; i < NS._compositorPending.length; i++) {
      const item = NS._compositorPending[i];
      registerCompositor(item.meta, item.factory);
    }
    NS._compositorPending.length = 0;
  }

  return Compositors;
});
