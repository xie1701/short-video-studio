/* camera_rig.js — 确定性连续摄影机、保单调三次样条与多景深投影运行时
 * 挂载：window.OpuscarRuntime.CameraRig / createCameraRig / monotone / track
 */
(function (root, factory) {
  const api = factory(root);
  if (typeof module === "object" && module && module.exports) {
    module.exports = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : window, function (root) {
  "use strict";

  const NS = (root.OpuscarRuntime = root.OpuscarRuntime || {});
  const TAU = Math.PI * 2;

  function toFinite(val, fallback) {
    const n = Number(val);
    return Number.isFinite(n) ? n : fallback;
  }

  /**
   * Fritsch-Carlson 保单调三次 Hermite 样条插值。
   * 输入：[[t0, v0], [t1, v1], ...]
   * 特性：相邻同号斜率区间绝无过冲，极值点斜率为 0，纯函数任意乱序可查询。
   */
  function monotone(rawKeys) {
    if (!Array.isArray(rawKeys) || rawKeys.length === 0) {
      return function () {
        return 0;
      };
    }

    const sorted = rawKeys
      .map(function (k, idx) {
        return { t: toFinite(k[0], 0), v: toFinite(k[1], 0), idx: idx };
      })
      .sort(function (a, b) {
        return a.t !== b.t ? a.t - b.t : a.idx - b.idx;
      });

    // 合并相同时间点，保留最后一个定义的值
    const pts = [];
    for (let i = 0; i < sorted.length; i++) {
      if (pts.length > 0 && Math.abs(sorted[i].t - pts[pts.length - 1].t) <= 1e-9) {
        pts[pts.length - 1] = sorted[i];
      } else {
        pts.push(sorted[i]);
      }
    }

    const n = pts.length;
    if (n === 1) {
      const c = pts[0].v;
      return function () {
        return c;
      };
    }

    const xs = new Float64Array(n);
    const ys = new Float64Array(n);
    for (let i = 0; i < n; i++) {
      xs[i] = pts[i].t;
      ys[i] = pts[i].v;
    }

    const sec = new Float64Array(n - 1);
    const tang = new Float64Array(n);
    for (let i = 0; i < n - 1; i++) {
      const dx = xs[i + 1] - xs[i];
      sec[i] = dx > 1e-12 ? (ys[i + 1] - ys[i]) / dx : 0;
    }

    tang[0] = sec[0];
    tang[n - 1] = sec[n - 2];
    for (let i = 1; i < n - 1; i++) {
      if (sec[i - 1] * sec[i] <= 0) {
        tang[i] = 0;
      } else {
        tang[i] = 0.5 * (sec[i - 1] + sec[i]);
      }
    }

    // Fritsch-Carlson 单调圆盘约束 (alpha^2 + beta^2 <= 9)
    for (let i = 0; i < n - 1; i++) {
      if (Math.abs(sec[i]) <= 1e-12) {
        tang[i] = 0;
        tang[i + 1] = 0;
        continue;
      }
      const alpha = tang[i] / sec[i];
      const beta = tang[i + 1] / sec[i];
      const magSq = alpha * alpha + beta * beta;
      if (magSq > 9) {
        const scale = 3 / Math.sqrt(magSq);
        tang[i] = scale * alpha * sec[i];
        tang[i + 1] = scale * beta * sec[i];
      }
    }

    return function evalMonotone(t) {
      const tt = toFinite(t, xs[0]);
      if (tt <= xs[0]) return ys[0];
      if (tt >= xs[n - 1]) return ys[n - 1];

      let lo = 0;
      let hi = n - 2;
      while (lo < hi) {
        const mid = (lo + hi) >> 1;
        if (tt > xs[mid + 1]) {
          lo = mid + 1;
        } else {
          hi = mid;
        }
      }
      const h = xs[lo + 1] - xs[lo];
      const u = (tt - xs[lo]) / h;
      const u2 = u * u;
      const u3 = u2 * u;

      const h00 = 2 * u3 - 3 * u2 + 1;
      const h10 = u3 - 2 * u2 + u;
      const h01 = -2 * u3 + 3 * u2;
      const h11 = u3 - u2;
      return h00 * ys[lo] + h10 * h * tang[lo] + h01 * ys[lo + 1] + h11 * h * tang[lo + 1];
    };
  }

  /**
   * 多维保单调轨迹：[[t0, [a, b, ...]], ...] -> (t) => [a(t), b(t), ...]
   */
  function track(keys) {
    if (!Array.isArray(keys) || keys.length === 0) {
      return function () {
        return [];
      };
    }
    const firstVal = keys[0][1];
    if (!Array.isArray(firstVal)) {
      const scalarFn = monotone(keys);
      return function (t) {
        return [scalarFn(t)];
      };
    }
    const dim = firstVal.length;
    const channels = [];
    for (let j = 0; j < dim; j++) {
      const chKeys = [];
      for (let i = 0; i < keys.length; i++) {
        const vec = Array.isArray(keys[i][1]) ? keys[i][1] : [];
        chKeys.push([keys[i][0], toFinite(vec[j], 0)]);
      }
      channels.push(monotone(chKeys));
    }
    return function evalTrack(t) {
      const out = new Array(dim);
      for (let j = 0; j < dim; j++) {
        out[j] = channels[j](t);
      }
      return out;
    };
  }

  /**
   * 规范化相机关键帧到 [x, y, log(zoom), rot] 四维向量。
   */
  function normalizeCameraKeys(keys) {
    if (!Array.isArray(keys) || keys.length === 0) {
      return [[0, [0, 0, 0, 0]]];
    }
    return keys.map(function (entry) {
      const t = toFinite(entry[0], 0);
      const v = Array.isArray(entry[1]) ? entry[1] : [0, 0, 1, 0];
      const x = toFinite(v[0], 0);
      const y = toFinite(v[1], 0);
      const zoom = Math.max(1e-4, toFinite(v[2], 1));
      const rot = toFinite(v[3], 0);
      return [t, [x, y, Math.log(zoom), rot]];
    });
  }

  /**
   * 创建连续摄影机系统。
   * 唯一 World -> Screen 投影源：w2s / applyCanvas / cssTransform 严格数学等价。
   */
  function createCameraRig(options) {
    const opts = options || {};
    const width = Math.max(1, toFinite(opts.width, 1080));
    const height = Math.max(1, toFinite(opts.height, 1920));
    const breatheAmp = Math.max(0, toFinite(opts.breatheAmp, 0.004));
    const breatheFreq = Math.max(0, toFinite(opts.breatheFreq, 0.35));
    const defaultPaperFactor = toFinite(opts.paperFactor, 0.5);

    const cx = width * 0.5;
    const cy = height * 0.5;
    const spline = track(normalizeCameraKeys(opts.keys));

    function stateAt(t) {
      const tt = toFinite(t, 0);
      const raw = spline(tt);
      let x = raw[0];
      let y = raw[1];
      let zoom = Math.exp(raw[2]);
      let rot = raw[3];

      if (breatheAmp > 0 && breatheFreq > 0) {
        const w = TAU * breatheFreq * tt;
        zoom *= 1 + breatheAmp * Math.sin(w);
        x += breatheAmp * width * 0.25 * Math.sin(w * 0.73 + 0.6);
        y += breatheAmp * height * 0.18 * Math.cos(w * 0.59 + 1.4);
        rot += breatheAmp * 0.35 * Math.sin(w * 0.47 + 2.1);
      }

      return {
        x: x,
        y: y,
        zoom: Math.max(0.05, zoom),
        rot: rot,
        paperX: x * defaultPaperFactor,
        paperY: y * defaultPaperFactor,
      };
    }

    function depthParams(t, depth) {
      const d = depth === undefined || depth === null ? 1.0 : toFinite(depth, 1.0);
      const st = stateAt(t);
      const effX = st.x * d;
      const effY = st.y * d;
      const effZoom = Math.max(0.05, 1 + (st.zoom - 1) * d);
      const effRot = st.rot * d;
      return { effX: effX, effY: effY, effZoom: effZoom, effRot: effRot, state: st };
    }

    function w2s(wx, wy, t, depth) {
      const p = depthParams(t, depth);
      const dx = toFinite(wx, 0) - p.effX;
      const dy = toFinite(wy, 0) - p.effY;
      const ang = -p.effRot;
      const cs = Math.cos(ang);
      const sn = Math.sin(ang);
      const rx = dx * cs - dy * sn;
      const ry = dx * sn + dy * cs;
      return {
        sx: cx + rx * p.effZoom,
        sy: cy + ry * p.effZoom,
        scale: p.effZoom,
      };
    }

    function s2w(sx, sy, t, depth) {
      const p = depthParams(t, depth);
      const rx = (toFinite(sx, cx) - cx) / p.effZoom;
      const ry = (toFinite(sy, cy) - cy) / p.effZoom;
      const ang = p.effRot;
      const cs = Math.cos(ang);
      const sn = Math.sin(ang);
      return {
        wx: rx * cs - ry * sn + p.effX,
        wy: rx * sn + ry * cs + p.effY,
      };
    }

    function applyCanvas(ctx, t, depth) {
      if (!ctx) return;
      const p = depthParams(t, depth);
      ctx.translate(cx, cy);
      ctx.scale(p.effZoom, p.effZoom);
      if (Math.abs(p.effRot) > 1e-9) {
        ctx.rotate(-p.effRot);
      }
      ctx.translate(-p.effX, -p.effY);
    }

    function cssTransform(t, depth) {
      const p = depthParams(t, depth);
      return (
        "translate(" +
        cx.toFixed(4) +
        "px, " +
        cy.toFixed(4) +
        "px) scale(" +
        p.effZoom.toFixed(6) +
        ") rotate(" +
        (-p.effRot).toFixed(6) +
        "rad) translate(" +
        (-p.effX).toFixed(4) +
        "px, " +
        (-p.effY).toFixed(4) +
        "px)"
      );
    }

    function paperCoords(t, factor) {
      const f = factor === undefined || factor === null ? defaultPaperFactor : toFinite(factor, 0.5);
      const st = stateAt(t);
      const ox = st.x * f;
      const oy = st.y * f;
      const pz = Math.max(0.15, 1 + (st.zoom - 1) * f);
      return [ox, oy, pz];
    }

    return {
      width: width,
      height: height,
      stateAt: stateAt,
      w2s: w2s,
      s2w: s2w,
      applyCanvas: applyCanvas,
      cssTransform: cssTransform,
      paperCoords: paperCoords,
    };
  }

  const CameraRig = {
    monotone: monotone,
    track: track,
    createCameraRig: createCameraRig,
  };

  NS.CameraRig = CameraRig;
  NS.monotone = monotone;
  NS.track = track;
  NS.createCameraRig = createCameraRig;

  return CameraRig;
});
