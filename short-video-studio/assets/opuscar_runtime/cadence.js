/* cadence.js — 分层帧率运行时（12fps 拍二 / 30fps 连续摄影机）、确定性噪声与手绘沸腾路径
 * 挂载：window.OpuscarRuntime.Cadence
 */
(function (root, factory) {
  const api = factory(root);
  if (typeof module === "object" && module && module.exports) {
    module.exports = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : window, function (root) {
  "use strict";

  const NS = (root.OpuscarRuntime = root.OpuscarRuntime || {});

  function clamp(x, lo, hi) {
    const a = lo === undefined ? 0 : lo;
    const b = hi === undefined ? 1 : hi;
    return Math.max(a, Math.min(b, x));
  }

  function lerp(a, b, t) {
    return a + (b - a) * t;
  }

  /**
   * 12fps 拍二量化时间：严禁负值，加微容差防止浮点临界帧闪烁。
   */
  function stepOnTwos(t, fps) {
    const rate = fps === undefined || fps === null ? 12 : Math.max(1e-3, Number(fps) || 12);
    const safeT = Math.max(0, Number(t) || 0);
    return Math.floor(safeT * rate + 1e-6) / rate;
  }

  /**
   * 分层时钟：摄影机走连续高帧率 tCam，手绘主体/材质沸腾走低帧率拍二 tMotion / boilIdx。
   */
  function layeredTime(t, opts) {
    const cfg = opts || {};
    const motionFps = cfg.motionFps === undefined ? 12 : Math.max(1e-3, Number(cfg.motionFps) || 12);
    const camFps = cfg.camFps === undefined ? 30 : Math.max(1e-3, Number(cfg.camFps) || 30);
    const safeT = Math.max(0, Number(t) || 0);
    const tMotion = stepOnTwos(safeT, motionFps);
    const boilIdx = Math.floor(safeT * motionFps + 1e-6);
    const camFrame = Math.floor(safeT * camFps + 1e-6);
    return {
      tCam: safeT,
      tMotion: tMotion,
      boilIdx: boilIdx,
      camFrame: camFrame,
      motionFps: motionFps,
      camFps: camFps,
    };
  }

  /**
   * 确定性 32 位 Mulberry32 PRNG，返回 () => [0, 1)。
   */
  function mulberry32(seed) {
    let a = (seed === undefined ? 1 : seed) >>> 0;
    return function nextRand() {
      a = (a + 0x6d2b79f5) | 0;
      let r = Math.imul(a ^ (a >>> 15), 1 | a);
      r = (r + Math.imul(r ^ (r >>> 7), 61 | r)) ^ r;
      return ((r ^ (r >>> 14)) >>> 0) / 4294967296;
    };
  }

  /**
   * 确定性 1D 哈希 -> [0, 1)。
   */
  function hash1(n) {
    const x = Math.sin(Number(n) * 127.1 + 311.7) * 43758.5453123;
    return x - Math.floor(x);
  }

  /**
   * 1D 平滑值噪声 -> [0, 1]。
   */
  function vnoise(x) {
    const v = Number(x) || 0;
    const i = Math.floor(v);
    const f = v - i;
    const u = f * f * (3 - 2 * f);
    return lerp(hash1(i), hash1(i + 1), u);
  }

  /**
   * 物理弹簧落定曲线 0 -> 1（带 1~2 次自然回弹）。
   */
  function springSettle(t, t0, k, z) {
    const start = t0 === undefined ? 0 : Number(t0) || 0;
    const dt = (Number(t) || 0) - start;
    if (dt <= 0) return 0;
    const stiff = k === undefined ? 7.5 : Math.max(0.1, Number(k) || 7.5);
    const damp = z === undefined ? 0.38 : Math.max(0.01, Number(z) || 0.38);
    if (damp >= 1) {
      return 1 - Math.exp(-stiff * dt) * (1 + stiff * dt);
    }
    const omega = stiff * Math.sqrt(1 - damp * damp) * 1.6;
    return 1 - Math.exp(-damp * stiff * dt) * Math.cos(omega * dt);
  }

  /**
   * 经典回弹缓动（Back Out）：0 -> 1 轻微过冲后落回 1。
   */
  function overshootBack(t, s) {
    const strength = s === undefined ? 1.65 : Number(s);
    const u = clamp(Number(t) || 0, 0, 1) - 1;
    return 1 + u * u * ((strength + 1) * u + strength);
  }

  /**
   * [a, b] 区间平滑 0 -> 1 -> 0 包络。
   */
  function env(t, a, b, fi, fo) {
    const tt = Number(t) || 0;
    const t0 = Number(a) || 0;
    const t1 = Number(b) || 0;
    if (t1 <= t0 || tt <= t0 || tt >= t1) return 0;
    const fadeIn = fi === undefined ? 0.25 : Math.max(0, Number(fi));
    const fadeOut = fo === undefined ? 0.25 : Math.max(0, Number(fo));
    const inPart = fadeIn <= 1e-6 ? 1 : clamp((tt - t0) / fadeIn, 0, 1);
    const outPart = fadeOut <= 1e-6 ? 1 : clamp((t1 - tt) / fadeOut, 0, 1);
    const sIn = inPart * inPart * (3 - 2 * inPart);
    const sOut = outPart * outPart * (3 - 2 * outPart);
    return Math.min(sIn, sOut);
  }

  function readPt(p) {
    if (Array.isArray(p)) return [Number(p[0]) || 0, Number(p[1]) || 0];
    return [Number(p && p.x) || 0, Number(p && p.y) || 0];
  }

  /**
   * 12fps 手绘线条有机沸腾路径：
   * 将输入点列按 segLen 细分为有机微段，沿局部法向施加由 boilIdx 驱动的确定性手绘抖动，
   * 并在 ctx（若提供）上构建平滑二次贝塞尔路径，同时返回扰动后的点列。
   */
  function wobblePath(ctx, pts, boilIdx, amp, opts) {
    if (!Array.isArray(pts) || pts.length < 2) return [];
    const cfg = opts || {};
    const amplitude = amp === undefined ? 1.4 : Math.max(0, Number(amp) || 0);
    const boil = Math.floor(Number(boilIdx) || 0);
    const seed = Number(cfg.seed) || 0;
    const segLen = Math.max(4, Number(cfg.segLen) || 14);
    const close = Boolean(cfg.close);

    const basePts = pts.map(readPt);
    if (close) {
      const first = basePts[0];
      const last = basePts[basePts.length - 1];
      if (Math.hypot(first[0] - last[0], first[1] - last[1]) > 1e-3) {
        basePts.push([first[0], first[1]]);
      }
    }

    const sampled = [];
    let vertexId = 0;

    for (let i = 0; i < basePts.length - 1; i++) {
      const p0 = basePts[i];
      const p1 = basePts[i + 1];
      const dx = p1[0] - p0[0];
      const dy = p1[1] - p0[1];
      const dist = Math.hypot(dx, dy);
      const steps = Math.max(1, Math.min(64, Math.ceil(dist / segLen)));
      const nx = dist > 1e-6 ? -dy / dist : 0;
      const ny = dist > 1e-6 ? dx / dist : 0;
      const tx = dist > 1e-6 ? dx / dist : 1;
      const ty = dist > 1e-6 ? dy / dist : 0;

      const startJ = i === 0 ? 0 : 1;
      for (let j = startJ; j <= steps; j++) {
        const u = j / steps;
        const bx = p0[0] + dx * u;
        const by = p0[1] + dy * u;
        const isEndpoint = !close && ((i === 0 && j === 0) || (i === basePts.length - 2 && j === steps));
        const endScale = isEndpoint ? 0.35 : 1.0;

        // 确定性时间沸腾：boil 改变时每个顶点偏移平滑刷新
        const keyN = vertexId * 1.73 + boil * 19.31 + seed * 7.13;
        const keyT = vertexId * 2.17 + boil * 23.71 + seed * 11.47 + 53.1;
        const offN = (vnoise(keyN) - 0.5) * 2 * amplitude * endScale;
        const offT = (vnoise(keyT) - 0.5) * 0.65 * amplitude * endScale;

        sampled.push([bx + nx * offN + tx * offT, by + ny * offN + ty * offT]);
        vertexId += 1;
      }
    }

    if (close && sampled.length > 2) {
      sampled[sampled.length - 1] = [sampled[0][0], sampled[0][1]];
    }

    if (ctx && typeof ctx.beginPath === "function" && sampled.length >= 2) {
      ctx.beginPath();
      ctx.moveTo(sampled[0][0], sampled[0][1]);
      if (sampled.length === 2) {
        ctx.lineTo(sampled[1][0], sampled[1][1]);
      } else {
        for (let i = 1; i < sampled.length - 1; i++) {
          const mx = 0.5 * (sampled[i][0] + sampled[i + 1][0]);
          const my = 0.5 * (sampled[i][1] + sampled[i + 1][1]);
          ctx.quadraticCurveTo(sampled[i][0], sampled[i][1], mx, my);
        }
        const last = sampled[sampled.length - 1];
        ctx.lineTo(last[0], last[1]);
      }
      if (close) ctx.closePath();
      if (cfg.fill) ctx.fill();
      if (cfg.stroke) ctx.stroke();
    }

    return sampled;
  }

  const Cadence = {
    stepOnTwos: stepOnTwos,
    layeredTime: layeredTime,
    mulberry32: mulberry32,
    hash1: hash1,
    vnoise: vnoise,
    springSettle: springSettle,
    overshootBack: overshootBack,
    env: env,
    wobblePath: wobblePath,
  };

  NS.Cadence = Cadence;
  NS.stepOnTwos = stepOnTwos;
  NS.layeredTime = layeredTime;
  NS.mulberry32 = mulberry32;
  NS.hash1 = hash1;
  NS.vnoise = vnoise;
  NS.springSettle = springSettle;
  NS.overshootBack = overshootBack;
  NS.env = env;
  NS.wobblePath = wobblePath;

  return Cadence;
});
