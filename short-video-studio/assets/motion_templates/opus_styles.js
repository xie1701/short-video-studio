(function (global) {
  "use strict";

  var CANVAS_W = 1080;
  var CANVAS_H = 1920;
  var SUBTITLE_SAFE_Y_MAX = 1160;
  var PRESET_IDS = [
    "ink_wash",
    "swiss_motion",
    "briefing_board",
    "sketchnote",
    "blueprint",
    "archive_lighttable",
    "dataviz_card"
  ];

  var ALIAS_MAP = {
    "ink-wash": "ink_wash",
    "inkwash": "ink_wash",
    "swiss-motion": "swiss_motion",
    "swissmotion": "swiss_motion",
    "briefing-board": "briefing_board",
    "briefingboard": "briefing_board",
    "sketch-note": "sketchnote",
    "blue-print": "blueprint",
    "archive-lighttable": "archive_lighttable",
    "archivelighttable": "archive_lighttable",
    "dataviz": "dataviz_card",
    "data-viz": "dataviz_card",
    "dataviz-card": "dataviz_card"
  };

  function clamp(v, lo, hi) {
    var a = lo === undefined ? 0 : lo;
    var b = hi === undefined ? 1 : hi;
    return Math.max(a, Math.min(b, Number(v) || 0));
  }

  function lerp(a, b, t) {
    return a + (b - a) * clamp(t, 0, 1);
  }

  function prog(t, t0, span) {
    return clamp((Number(t || 0) - Number(t0 || 0)) / Math.max(0.001, Number(span || 1)), 0, 1);
  }

  function easeOutCubic(t) {
    var x = clamp(t, 0, 1);
    return 1 - Math.pow(1 - x, 3);
  }

  function easeOutExpo(t) {
    var x = clamp(t, 0, 1);
    return x >= 1 ? 1 : 1 - Math.pow(2, -10 * x);
  }

  function easeOutBack(t, s) {
    var k = s === undefined ? 1.55 : s;
    var u = clamp(t, 0, 1) - 1;
    return 1 + (k + 1) * u * u * u + k * u * u;
  }

  // 精确求值 cubic-bezier(0.7, 0, 0.2, 1)（无反弹卡点曲线）
  function snapEase(t) {
    var x = clamp(t, 0, 1);
    if (x <= 0 || x >= 1) return x;
    var p1x = 0.7, p1y = 0.0, p2x = 0.2, p2y = 1.0;
    var u = x;
    for (var i = 0; i < 6; i++) {
      var inv = 1 - u;
      var bx = 3 * inv * inv * u * p1x + 3 * inv * u * u * p2x + u * u * u;
      var dx = 3 * inv * inv * p1x + 6 * inv * u * (p2x - p1x) + 3 * u * u * (1 - p2x);
      if (Math.abs(dx) < 1e-5) break;
      u = clamp(u - (bx - x) / dx, 0, 1);
    }
    var invU = 1 - u;
    return 3 * invU * invU * u * p1y + 3 * invU * u * u * p2y + u * u * u;
  }

  // 闭式阻尼弹簧（纯时间函数，zeta < 1 时带细腻自然微过冲）
  function dampedSpring(t, t0, freq, zeta) {
    var x = Number(t || 0) - Number(t0 || 0);
    if (x <= 0) return 0;
    if (x > 2.5) return 1;
    var w = 2 * Math.PI * (freq || 2.25);
    var z = clamp(zeta === undefined ? 0.60 : zeta, 0.05, 0.99);
    var wd = w * Math.sqrt(Math.max(1e-6, 1 - z * z));
    return 1 - Math.exp(-z * w * x) * (Math.cos(wd * x) + (z * w / wd) * Math.sin(wd * x));
  }

  function staggerProgress(t, idx, baseT0, stepSec, presetId) {
    var tStart = (baseT0 === undefined ? 0.08 : baseT0) + Math.max(0, idx || 0) * (stepSec === undefined ? 0.09 : stepSec);
    var pid = normalizePresetId(presetId);
    if (pid === "swiss_motion") {
      return snapEase(prog(t, tStart, 0.28));
    }
    if (pid === "archive_lighttable") {
      return easeOutCubic(prog(t, tStart, 0.34));
    }
    if (pid === "ink_wash") {
      return easeOutExpo(prog(t, tStart, 0.44));
    }
    if (pid === "blueprint") {
      return dampedSpring(t, tStart, 2.35, 0.72);
    }
    return dampedSpring(t, tStart, 2.25, 0.58);
  }

  // 确定性 Mulberry32 伪随机数生成器
  function mulberry32(seed) {
    var a = (Number(seed) || 1337) >>> 0;
    return function () {
      a |= 0;
      a = (a + 0x6D2B79F5) | 0;
      var r = Math.imul(a ^ (a >>> 15), 1 | a);
      r = (r + Math.imul(r ^ (r >>> 7), 61 | r)) ^ r;
      return ((r ^ (r >>> 14)) >>> 0) / 4294967296;
    };
  }

  function hash2D(ix, iy, seed) {
    var h = (Math.imul(ix | 0, 374761393) + Math.imul(iy | 0, 668265263) + Math.imul((seed | 0) || 17, 2147483647)) | 0;
    h = Math.imul(h ^ (h >>> 13), 1274126177) | 0;
    return ((h ^ (h >>> 16)) >>> 0) / 4294967296;
  }

  function valueNoise2D(x, y, seed) {
    var ix = Math.floor(x);
    var iy = Math.floor(y);
    var fx = x - ix;
    var fy = y - iy;
    var u = fx * fx * (3 - 2 * fx);
    var v = fy * fy * (3 - 2 * fy);
    var a = hash2D(ix, iy, seed);
    var b = hash2D(ix + 1, iy, seed);
    var c = hash2D(ix, iy + 1, seed);
    var d = hash2D(ix + 1, iy + 1, seed);
    return (a * (1 - u) + b * u) * (1 - v) + (c * (1 - u) + d * u) * v;
  }

  function fbm2D(x, y, seed, octaves) {
    var oct = Math.max(1, Math.min(5, octaves || 3));
    var sum = 0;
    var amp = 0.5;
    var freq = 1;
    var norm = 0;
    for (var i = 0; i < oct; i++) {
      sum += amp * valueNoise2D(x * freq, y * freq, (seed || 101) + i * 97);
      norm += amp;
      amp *= 0.5;
      freq *= 2.02;
    }
    return norm > 0 ? sum / norm : 0;
  }

  function clampSafeY(y, height, maxY) {
    var limit = maxY === undefined ? SUBTITLE_SAFE_Y_MAX : maxY;
    var h = Math.max(0, Number(height || 0));
    return Math.max(0, Math.min(Number(y || 0), limit - h));
  }

  function normalizePresetId(name) {
    if (!name) return null;
    var raw = String(name).trim().toLowerCase();
    if (PRESET_IDS.indexOf(raw) >= 0) return raw;
    if (ALIAS_MAP[raw]) return ALIAS_MAP[raw];
    var under = raw.replace(/-/g, "_");
    if (PRESET_IDS.indexOf(under) >= 0) return under;
    return null;
  }

  var OPUS_PRESETS = {
    ink_wash: {
      id: "ink_wash",
      name: "水墨宣纸",
      kickerPrefix: "",
      isLight: true,
      seed: 10881,
      bgHex: "#F2ECDE",
      bgGradTop: "#F6F1E4",
      bgGradBot: "#EAE1CD",
      surfaceBg: "rgba(253, 250, 242, 0.88)",
      surfaceBorder: "rgba(32, 30, 26, 0.18)",
      inkHex: "#181816",
      subInkHex: "#545047",
      accentHex: "#B02E22",
      accentTextHex: "#FFFFFF",
      accent2Hex: "#2A2926",
      accent2TextHex: "#FFFFFF",
      fontRole: "serif",
      cardRadius: "10px",
      shadowCss: "0 14px 36px rgba(34, 28, 18, 0.10)",
      badgeKind: "seal",
      springMotion: false
    },
    swiss_motion: {
      id: "swiss_motion",
      name: "瑞士平面",
      kickerPrefix: "",
      isLight: true,
      seed: 20491,
      bgHex: "#EAE9E5",
      bgGradTop: "#ECEBE7",
      bgGradBot: "#E3E2DD",
      surfaceBg: "#FFFFFF",
      surfaceBorder: "#111111",
      inkHex: "#111111",
      subInkHex: "#52525B",
      accentHex: "#E30613",
      accentTextHex: "#FFFFFF",
      accent2Hex: "#111111",
      accent2TextHex: "#FFFFFF",
      fontRole: "sans",
      cardRadius: "2px",
      shadowCss: "6px 6px 0 rgba(17, 17, 17, 0.12)",
      badgeKind: "block",
      springMotion: false
    },
    briefing_board: {
      id: "briefing_board",
      name: "工程简报",
      kickerPrefix: "",
      isLight: true,
      seed: 31773,
      bgHex: "#EEF1F4",
      bgGradTop: "#F6F8FA",
      bgGradBot: "#E3E8EE",
      surfaceBg: "rgba(255, 255, 255, 0.94)",
      surfaceBorder: "rgba(31, 36, 45, 0.22)",
      inkHex: "#1F242D",
      subInkHex: "#4B5563",
      accentHex: "#1D4ED8",
      accentTextHex: "#FFFFFF",
      accent2Hex: "#DC2626",
      accent2TextHex: "#FFFFFF",
      fontRole: "sans",
      cardRadius: "14px",
      shadowCss: "0 14px 32px rgba(15, 23, 42, 0.12)",
      badgeKind: "magnet",
      springMotion: true
    },
    sketchnote: {
      id: "sketchnote",
      name: "点阵手账",
      kickerPrefix: "",
      isLight: true,
      seed: 42917,
      bgHex: "#FBFAF6",
      bgGradTop: "#FCFBF7",
      bgGradBot: "#F3EFE5",
      surfaceBg: "#FFFFFF",
      surfaceBorder: "#1E1E22",
      inkHex: "#1E1E22",
      subInkHex: "#5B5852",
      accentHex: "#FFCD28",
      accentTextHex: "#1E1E22",
      accent2Hex: "#52525B",
      accent2TextHex: "#FFFFFF",
      fontRole: "hand",
      cardRadius: "16px",
      shadowCss: "8px 9px 0 rgba(82, 82, 92, 0.18)",
      badgeKind: "ribbon",
      springMotion: true
    },
    blueprint: {
      id: "blueprint",
      name: "工程蓝晒",
      kickerPrefix: "",
      isLight: false,
      seed: 53889,
      bgHex: "#18336B",
      bgGradTop: "#1E4185",
      bgGradBot: "#122652",
      surfaceBg: "rgba(18, 42, 92, 0.86)",
      surfaceBorder: "rgba(231, 240, 249, 0.56)",
      inkHex: "#E7F0F9",
      subInkHex: "#B8D0EA",
      accentHex: "#E7F0F9",
      accentTextHex: "#13295A",
      accent2Hex: "#E11D48",
      accent2TextHex: "#FFFFFF",
      fontRole: "sans",
      cardRadius: "6px",
      shadowCss: "0 16px 38px rgba(7, 16, 40, 0.44)",
      badgeKind: "balloon",
      springMotion: true
    },
    archive_lighttable: {
      id: "archive_lighttable",
      name: "档案灯箱",
      kickerPrefix: "",
      isLight: true,
      seed: 64231,
      bgHex: "#F4F7FA",
      bgGradTop: "#FAFBFD",
      bgGradBot: "#EAEFF5",
      surfaceBg: "rgba(255, 255, 255, 0.94)",
      surfaceBorder: "rgba(21, 23, 26, 0.20)",
      inkHex: "#15171A",
      subInkHex: "#4E5663",
      accentHex: "#FF5A1F",
      accentTextHex: "#FFFFFF",
      accent2Hex: "#15171A",
      accent2TextHex: "#FFFFFF",
      fontRole: "serif_bold",
      cardRadius: "10px",
      shadowCss: "0 14px 34px rgba(15, 23, 42, 0.10)",
      badgeKind: "loupe",
      springMotion: false
    },
    dataviz_card: {
      id: "dataviz_card",
      name: "数据手稿",
      kickerPrefix: "",
      isLight: true,
      seed: 75931,
      bgHex: "#FAF6EE",
      bgGradTop: "#FCF9F2",
      bgGradBot: "#F1EAE0",
      surfaceBg: "rgba(255, 255, 255, 0.93)",
      surfaceBorder: "rgba(28, 25, 23, 0.18)",
      inkHex: "#1C1917",
      subInkHex: "#57534E",
      accentHex: "#2563EB",
      accentTextHex: "#FFFFFF",
      accent2Hex: "#DC2626",
      accent2TextHex: "#FFFFFF",
      fontRole: "serif_bold",
      cardRadius: "14px",
      shadowCss: "0 12px 30px rgba(28, 25, 23, 0.10)",
      badgeKind: "axis",
      springMotion: true
    }
  };

  function getPreset(name) {
    var id = normalizePresetId(name);
    if (!id) return null;
    return OPUS_PRESETS[id] || null;
  }

  // 离屏静态底图缓存，消除每帧重复生成纸纹开销并保证 100% 跨帧确定性
  var _STATIC_BACKDROP_CACHE = {};

  function _drawPaperNoiseAndFibers(ctx, W, H, seed, fiberCount, fleckColor, fiberColor) {
    var rnd = mulberry32(seed);
    ctx.save();
    ctx.strokeStyle = fiberColor;
    ctx.lineCap = "round";
    for (var i = 0; i < fiberCount; i++) {
      var x0 = rnd() * W;
      var y0 = rnd() * H;
      var ang = rnd() * Math.PI * 2;
      var len = 14 + rnd() * 44;
      ctx.lineWidth = 0.7 + rnd() * 1.1;
      ctx.beginPath();
      ctx.moveTo(x0, y0);
      ctx.quadraticCurveTo(
        x0 + Math.cos(ang + 0.3) * len * 0.5,
        y0 + Math.sin(ang + 0.3) * len * 0.5,
        x0 + Math.cos(ang) * len,
        y0 + Math.sin(ang) * len
      );
      ctx.stroke();
    }
    ctx.fillStyle = fleckColor;
    for (var j = 0; j < Math.round(fiberCount * 0.85); j++) {
      var px = rnd() * W;
      var py = rnd() * H;
      var pr = 0.6 + rnd() * 1.4;
      ctx.fillRect(px, py, pr, pr);
    }
    ctx.restore();
  }

  function _buildStaticBackdrop(presetId, W, H) {
    var preset = getPreset(presetId) || OPUS_PRESETS.briefing_board;
    var off = document.createElement("canvas");
    off.width = W;
    off.height = H;
    var ctx = off.getContext("2d");
    if (!ctx) return off;

    // 1. 基底渐变铺底
    var bgG = ctx.createLinearGradient(0, 0, 0, H);
    bgG.addColorStop(0, preset.bgGradTop);
    bgG.addColorStop(1, preset.bgGradBot);
    ctx.fillStyle = bgG;
    ctx.fillRect(0, 0, W, H);

    var rnd = mulberry32(preset.seed);

    if (preset.id === "ink_wash") {
      // 宣纸云母斑驳与右上留白淡墨远山剪影（y < 1160 安全构图）
      for (var m = 0; m < 18; m++) {
        var cx = rnd() * W;
        var cy = rnd() * H;
        var rad = 180 + rnd() * 340;
        var mg = ctx.createRadialGradient(cx, cy, 10, cx, cy, rad);
        mg.addColorStop(0, "rgba(218, 206, 178, 0.16)");
        mg.addColorStop(1, "rgba(218, 206, 178, 0)");
        ctx.fillStyle = mg;
        ctx.fillRect(cx - rad, cy - rad, rad * 2, rad * 2);
      }
      // 远山淡墨层（仅置于上部天际 y: 120..360，保留大量呼吸留白）
      ctx.save();
      ctx.fillStyle = "rgba(40, 40, 38, 0.065)";
      ctx.beginPath();
      ctx.moveTo(0, 320);
      for (var sx = 0; sx <= W; sx += 48) {
        var nVal = fbm2D(sx * 0.004, 1.7, preset.seed, 3);
        ctx.lineTo(sx, 205 + nVal * 95);
      }
      ctx.lineTo(W, 380);
      ctx.lineTo(0, 380);
      ctx.closePath();
      ctx.fill();
      ctx.restore();
      _drawPaperNoiseAndFibers(ctx, W, H, preset.seed + 7, 190, "rgba(90,74,50,0.065)", "rgba(120,104,76,0.08)");
    } else if (preset.id === "swiss_motion") {
      // 瑞士 12 列结构网格 + 24px 水平韵律线（无噪点，绝对清晰锐利）
      ctx.save();
      ctx.strokeStyle = "rgba(17, 17, 17, 0.075)";
      ctx.lineWidth = 1;
      var marginX = 56;
      var colW = (W - marginX * 2) / 12;
      for (var c = 0; c <= 12; c++) {
        var gx = Math.round(marginX + c * colW) + 0.5;
        ctx.beginPath();
        ctx.moveTo(gx, 0);
        ctx.lineTo(gx, H);
        ctx.stroke();
      }
      ctx.strokeStyle = "rgba(17, 17, 17, 0.045)";
      for (var gy = 48; gy < H; gy += 72) {
        ctx.beginPath();
        ctx.moveTo(0, gy + 0.5);
        ctx.lineTo(W, gy + 0.5);
        ctx.stroke();
      }
      // 左侧垂直秩序红杠与顶部细黑压条（全部位于 y < 1160 安全区内）
      ctx.fillStyle = "#E30613";
      ctx.fillRect(32, 168, 8, 940);
      ctx.fillStyle = "#111111";
      ctx.fillRect(56, 152, W - 112, 3);
      ctx.restore();
    } else if (preset.id === "briefing_board") {
      // 搪瓷白板窗光反光 + 擦除幽灵残迹 + 精密网格
      var wg = ctx.createLinearGradient(W * 0.15, 0, W * 0.9, H * 0.65);
      wg.addColorStop(0, "rgba(255, 255, 255, 0.55)");
      wg.addColorStop(0.45, "rgba(255, 255, 255, 0.06)");
      wg.addColorStop(1, "rgba(148, 163, 184, 0.08)");
      ctx.fillStyle = wg;
      ctx.fillRect(0, 0, W, H);
      ctx.save();
      ctx.strokeStyle = "rgba(31, 36, 45, 0.06)";
      ctx.lineWidth = 1.2;
      for (var bx = 64; bx < W; bx += 96) {
        ctx.beginPath(); ctx.moveTo(bx, 0); ctx.lineTo(bx, H); ctx.stroke();
      }
      for (var by = 80; by < H; by += 96) {
        ctx.beginPath(); ctx.moveTo(0, by); ctx.lineTo(W, by); ctx.stroke();
      }
      // 擦除过的幽灵马克笔斜迹
      ctx.strokeStyle = "rgba(29, 78, 216, 0.05)";
      ctx.lineWidth = 14;
      ctx.lineCap = "round";
      for (var g = 0; g < 4; g++) {
        var yG = 240 + g * 210;
        ctx.beginPath();
        ctx.moveTo(110 + g * 40, yG);
        ctx.quadraticCurveTo(460, yG - 22, 820, yG + 14);
        ctx.stroke();
      }
      // 白板外框线
      ctx.strokeStyle = "rgba(100, 116, 139, 0.25)";
      ctx.lineWidth = 3;
      ctx.strokeRect(24, 24, W - 48, H - 48);
      ctx.restore();
    } else if (preset.id === "sketchnote") {
      // 26px 暖灰手账圆点阵 + 轻纸纤维
      _drawPaperNoiseAndFibers(ctx, W, H, preset.seed + 3, 95, "rgba(91,88,82,0.04)", "rgba(91,88,82,0.05)");
      ctx.save();
      ctx.fillStyle = "rgba(120, 113, 102, 0.28)";
      var pitch = 28;
      for (var dy = 28; dy < H; dy += pitch) {
        for (var dx = 28; dx < W; dx += pitch) {
          ctx.beginPath();
          ctx.arc(dx, dy, 1.4, 0, Math.PI * 2);
          ctx.fill();
        }
      }
      // 左上角一抹手绘荧光黄笔刷底带（y < 1160）
      ctx.fillStyle = "rgba(255, 205, 40, 0.28)";
      ctx.beginPath();
      ctx.roundRect(62, 174, 340, 28, 12);
      ctx.fill();
      ctx.restore();
    } else if (preset.id === "blueprint") {
      // 普鲁士蓝晒涂层深浅云斑 + 折痕 + 工程制图边框与剖面线
      for (var b = 0; b < 24; b++) {
        var bx0 = rnd() * W;
        var by0 = rnd() * H;
        var br = 160 + rnd() * 340;
        var bgR = ctx.createRadialGradient(bx0, by0, 10, bx0, by0, br);
        bgR.addColorStop(0, b % 2 === 0 ? "rgba(56, 114, 204, 0.16)" : "rgba(10, 24, 58, 0.22)");
        bgR.addColorStop(1, "rgba(24, 51, 107, 0)");
        ctx.fillStyle = bgR;
        ctx.fillRect(bx0 - br, by0 - br, br * 2, br * 2);
      }
      // 工程方格网
      ctx.save();
      ctx.strokeStyle = "rgba(231, 240, 249, 0.11)";
      ctx.lineWidth = 1;
      for (var x1 = 48; x1 < W; x1 += 48) {
        ctx.beginPath(); ctx.moveTo(x1 + 0.5, 0); ctx.lineTo(x1 + 0.5, H); ctx.stroke();
      }
      for (var y1 = 48; y1 < H; y1 += 48) {
        ctx.beginPath(); ctx.moveTo(0, y1 + 0.5); ctx.lineTo(W, y1 + 0.5); ctx.stroke();
      }
      ctx.strokeStyle = "rgba(231, 240, 249, 0.20)";
      ctx.lineWidth = 1.4;
      for (var x2 = 48; x2 < W; x2 += 192) {
        ctx.beginPath(); ctx.moveTo(x2 + 0.5, 0); ctx.lineTo(x2 + 0.5, H); ctx.stroke();
      }
      for (var y2 = 48; y2 < H; y2 += 192) {
        ctx.beginPath(); ctx.moveTo(0, y2 + 0.5); ctx.lineTo(W, y2 + 0.5); ctx.stroke();
      }
      // 十字折痕（高光+阴影双线）
      ctx.strokeStyle = "rgba(231, 240, 249, 0.14)";
      ctx.lineWidth = 1.5;
      ctx.beginPath(); ctx.moveTo(0, 640); ctx.lineTo(W, 640); ctx.stroke();
      ctx.strokeStyle = "rgba(8, 16, 38, 0.28)";
      ctx.beginPath(); ctx.moveTo(0, 642); ctx.lineTo(W, 642); ctx.stroke();
      // 工程双线外框（避开底部字幕区域）
      ctx.strokeStyle = "rgba(231, 240, 249, 0.52)";
      ctx.lineWidth = 2.5;
      ctx.strokeRect(32, 136, W - 64, 1004);
      ctx.strokeStyle = "rgba(231, 240, 249, 0.24)";
      ctx.lineWidth = 1;
      ctx.strokeRect(42, 146, W - 84, 984);
      // 45度角落剖面线
      ctx.strokeStyle = "rgba(231, 240, 249, 0.26)";
      ctx.lineWidth = 1.2;
      for (var h = 0; h < 64; h += 10) {
        ctx.beginPath();
        ctx.moveTo(42, 146 + h);
        ctx.lineTo(42 + h, 146);
        ctx.stroke();
      }
      ctx.restore();
      _drawPaperNoiseAndFibers(ctx, W, H, preset.seed + 19, 130, "rgba(231,240,249,0.06)", "rgba(231,240,249,0.05)");
    } else if (preset.id === "archive_lighttable") {
      // 冷白灯箱透光渐变 + 精密刻度尺 + 准星定位线
      var lg = ctx.createRadialGradient(W * 0.5, H * 0.34, 40, W * 0.5, H * 0.34, 820);
      lg.addColorStop(0, "rgba(255, 255, 255, 0.90)");
      lg.addColorStop(1, "rgba(220, 228, 238, 0.35)");
      ctx.fillStyle = lg;
      ctx.fillRect(0, 0, W, H);
      ctx.save();
      ctx.strokeStyle = "rgba(21, 23, 26, 0.07)";
      ctx.lineWidth = 1;
      for (var ax = 56; ax < W; ax += 80) {
        ctx.beginPath(); ctx.moveTo(ax + 0.5, 140); ctx.lineTo(ax + 0.5, 1140); ctx.stroke();
      }
      // 顶部光学标尺刻度（y=154）
      ctx.strokeStyle = "rgba(21, 23, 26, 0.35)";
      ctx.lineWidth = 1.5;
      ctx.beginPath(); ctx.moveTo(56, 156); ctx.lineTo(W - 56, 156); ctx.stroke();
      for (var tx = 56; tx <= W - 56; tx += 16) {
        var tickH = ((tx - 56) % 80 === 0) ? 14 : 7;
        ctx.beginPath(); ctx.moveTo(tx + 0.5, 156); ctx.lineTo(tx + 0.5, 156 - tickH); ctx.stroke();
      }
      // 信号橙精密对位角标
      ctx.strokeStyle = "#FF5A1F";
      ctx.lineWidth = 2.4;
      ctx.beginPath();
      ctx.moveTo(56, 186); ctx.lineTo(56, 166); ctx.lineTo(76, 166);
      ctx.moveTo(W - 56, 186); ctx.lineTo(W - 56, 166); ctx.lineTo(W - 76, 166);
      ctx.stroke();
      ctx.restore();
      _drawPaperNoiseAndFibers(ctx, W, H, preset.seed + 13, 85, "rgba(21,23,26,0.035)", "rgba(100,116,139,0.04)");
    } else if (preset.id === "dataviz_card") {
      // 暖奶油坐标纸 + 双阶方格网 + 左侧红蓝数据参考轴
      _drawPaperNoiseAndFibers(ctx, W, H, preset.seed + 23, 120, "rgba(87,83,78,0.045)", "rgba(87,83,78,0.05)");
      ctx.save();
      ctx.strokeStyle = "rgba(120, 113, 108, 0.09)";
      ctx.lineWidth = 1;
      for (var dx1 = 48; dx1 < W; dx1 += 48) {
        ctx.beginPath(); ctx.moveTo(dx1 + 0.5, 0); ctx.lineTo(dx1 + 0.5, H); ctx.stroke();
      }
      for (var dy1 = 48; dy1 < H; dy1 += 48) {
        ctx.beginPath(); ctx.moveTo(0, dy1 + 0.5); ctx.lineTo(W, dy1 + 0.5); ctx.stroke();
      }
      // 坐标基准轴
      ctx.strokeStyle = "rgba(28, 25, 23, 0.25)";
      ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.moveTo(54, 178); ctx.lineTo(54, 1126); ctx.lineTo(W - 54, 1126);
      ctx.stroke();
      // 右上 RdBu 色阶小图例条
      var ramp = ["#2166AC", "#67A9CF", "#F7F7F7", "#EF8A62", "#B2182B"];
      for (var ri = 0; ri < ramp.length; ri++) {
        ctx.fillStyle = ramp[ri];
        ctx.fillRect(W - 220 + ri * 32, 164, 28, 8);
      }
      ctx.restore();
    }

    return off;
  }

  function renderBackdropCanvas(canvas, presetId, t, opts) {
    if (!canvas) return;
    var pid = normalizePresetId(presetId);
    if (!pid) return;
    var preset = OPUS_PRESETS[pid];
    var W = canvas.width || CANVAS_W;
    var H = canvas.height || CANVAS_H;
    var ctx = canvas.getContext("2d");
    if (!ctx) return;

    var cacheKey = pid + "_" + W + "x" + H;
    if (!_STATIC_BACKDROP_CACHE[cacheKey]) {
      _STATIC_BACKDROP_CACHE[cacheKey] = _buildStaticBackdrop(pid, W, H);
    }
    ctx.clearRect(0, 0, W, H);
    ctx.drawImage(_STATIC_BACKDROP_CACHE[cacheKey], 0, 0);

    // 确定性动态微动层（避免死屏冻帧，保持全帧 100% 纯函数与高可读性）
    var curT = Number(t || 0);
    var wave = 0.5 + 0.5 * Math.sin(curT * 2.1);
    ctx.save();
    if (pid === "blueprint") {
      // 晒图游标扫线 + 右上角实时相位刻度点（严格在 y < 1160）
      var scanY = 170 + ((curT * 88) % 920);
      var sg = ctx.createLinearGradient(0, scanY - 26, 0, scanY + 26);
      sg.addColorStop(0, "rgba(231, 240, 249, 0)");
      sg.addColorStop(0.5, "rgba(231, 240, 249, 0.07)");
      sg.addColorStop(1, "rgba(231, 240, 249, 0)");
      ctx.fillStyle = sg;
      ctx.fillRect(42, scanY - 26, W - 84, 52);
    } else if (pid === "ink_wash") {
      // 水墨云气微流
      var driftX = Math.sin(curT * 0.7) * 28;
      var ig = ctx.createRadialGradient(260 + driftX, 240, 12, 260 + driftX, 240, 260);
      ig.addColorStop(0, "rgba(40, 40, 38, " + (0.04 + wave * 0.03).toFixed(3) + ")");
      ig.addColorStop(1, "rgba(40, 40, 38, 0)");
      ctx.fillStyle = ig;
      ctx.fillRect(0, 0, 580, 520);
    } else if (pid === "archive_lighttable") {
      // 灯箱背光呼吸柔扫
      var lx = 260 + wave * 520;
      var ag = ctx.createRadialGradient(lx, 420, 20, lx, 420, 460);
      ag.addColorStop(0, "rgba(255, 255, 255, 0.35)");
      ag.addColorStop(1, "rgba(255, 255, 255, 0)");
      ctx.fillStyle = ag;
      ctx.fillRect(40, 140, W - 80, 980);
    } else if (pid === "swiss_motion") {
      // 左上红色信号游标按周期微跳
      var barW = 72 + Math.round(wave * 36);
      ctx.fillStyle = "#E30613";
      ctx.fillRect(56, 152, barW, 6);
    } else {
      // 通用消色差/柔和光线微呼吸（y < 1160，确保 R≈G≈B 不产生色偏）
      var alphaB = 0.02 + 0.04 * wave;
      var col = preset.isLight ? "rgba(20, 20, 20, " : "rgba(255, 255, 255, ";
      var rg = ctx.createRadialGradient(W * 0.5, 560, 20, W * 0.5, 560, 480);
      rg.addColorStop(0, col + alphaB.toFixed(4) + ")");
      rg.addColorStop(1, col + "0)");
      ctx.fillStyle = rg;
      ctx.fillRect(40, 160, W - 80, 960);
    }
    ctx.restore();
  }

  function _escHtml(s) {
    return String(s || "").replace(/[&<>"]/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c];
    });
  }

  function buildSealOrStampHtml(presetId, labelText) {
    var p = getPreset(presetId);
    if (!p) return "";
    var raw = String(labelText || "").trim();
    var chars = Array.from(raw);
    var safeRaw = chars.length === 0 ? "要点" : (chars.length <= 6 ? raw : "要点");
    var txt = _escHtml(safeRaw);
    if (p.id === "ink_wash") {
      return '<div class="opus-seal" style="display:inline-flex;align-items:center;justify-content:center;white-space:nowrap;padding:6px 14px;border:3px solid #B02E22;color:#B02E22;border-radius:4px;font-weight:900;letter-spacing:2px;background:rgba(252,249,240,0.85);box-shadow:0 2px 8px rgba(176,46,34,0.16);transform:rotate(-2deg);">' + txt + '</div>';
    }
    if (p.id === "blueprint") {
      return '<div class="opus-stamp" style="display:inline-flex;align-items:center;white-space:nowrap;padding:6px 18px;border:3px solid #E11D48;color:#FFE4E6;background:rgba(225,29,72,0.22);border-radius:6px;font-weight:800;letter-spacing:3px;transform:rotate(-3deg);">' + txt + '</div>';
    }
    if (p.id === "briefing_board") {
      return '<div class="opus-stamp" style="display:inline-flex;align-items:center;white-space:nowrap;padding:6px 18px;border:3px solid #DC2626;color:#DC2626;background:rgba(255,255,255,0.85);border-radius:6px;font-weight:900;letter-spacing:2px;transform:rotate(-2deg);">' + txt + '</div>';
    }
    return '<div class="opus-stamp" style="display:inline-flex;align-items:center;white-space:nowrap;padding:6px 16px;border-radius:8px;background:' + p.accentHex + ';color:' + p.accentTextHex + ';font-weight:800;letter-spacing:2px;">' + txt + '</div>';
  }

  var api = {
    CANVAS_W: CANVAS_W,
    CANVAS_H: CANVAS_H,
    SUBTITLE_SAFE_Y_MAX: SUBTITLE_SAFE_Y_MAX,
    PRESET_IDS: PRESET_IDS,
    OPUS_PRESETS: OPUS_PRESETS,
    clamp: clamp,
    lerp: lerp,
    prog: prog,
    easeOutCubic: easeOutCubic,
    easeOutExpo: easeOutExpo,
    easeOutBack: easeOutBack,
    snapEase: snapEase,
    dampedSpring: dampedSpring,
    staggerProgress: staggerProgress,
    mulberry32: mulberry32,
    hash2D: hash2D,
    valueNoise2D: valueNoise2D,
    fbm2D: fbm2D,
    clampSafeY: clampSafeY,
    normalizePresetId: normalizePresetId,
    getPreset: getPreset,
    renderBackdropCanvas: renderBackdropCanvas,
    buildSealOrStampHtml: buildSealOrStampHtml
  };

  global.OpusStyles = api;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})(typeof window !== "undefined" ? window : globalThis);
