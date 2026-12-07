#!/usr/bin/env node
/**
 * capture_html_video.mjs
 * 确定性 HTML / Canvas / SVG / WebGL2 / HyperFrames 无头浏览器逐帧抓取与 FFmpeg H.264/BT.709 编码桥
 * 契约：页面就绪置位 window.READY = true，并暴露 window.seek(t, frameCenterT) / window.render(t) 或 window.__timelines.main.seek(t)。
 * 模式：
 *   1) 单任务渲染（支持 macOS Metal GPU、WATCH_GL_LOST 硬拦截、多 Worker 分片并发、后置胶片颗粒、超时熔断、事件导出）：
 *      node capture_html_video.mjs <project_dir> [--page index.html] [--fps 30] [--dur 12] [--size 1080x1920]
 *        [--from 0 --to 6] [--blur 1 --shutter 0.5] [--query "ratio=16x9"] [--out out.mp4] [--start 0] [--frames N]
 *        [--alpha] [--jpeg] [--workers 1] [--film-grain 0] [--timeout-sec 900] [--no-gpu]
 *        [--export-events events.json] [--smoke-json smoke.json] [--smoke-checkpoints]
 *   2) 阅读时长硬门禁（基于 window.TEXTS(t) 契约；退出码 0=通过 / 1=失败 / 2=NOT_CHECKED）：
 *      node capture_html_video.mjs <project_dir> --readcheck [--page index.html] [--size 1080x1920]
 *        [--readcheck-step 0.04] [--readcheck-out readcheck.json] [--query "..."]
 *   3) 单浏览器实例多幕批处理：
 *      node capture_html_video.mjs --batch-json <batch_manifest.json>
 *   4) 三拍跳转纯函数校验：
 *      node capture_html_video.mjs <project_dir> --verify [--page anim_starter.html] [--samples 7] [--tol 12] [--query "ratio=16x9"]
 *   5) 静帧与场景联系表：
 *      node capture_html_video.mjs <project_dir> --stills scenes|every|boundaries [--page anim_starter.html] [--out-dir out/stills] [--step 1.0]
 *   6) 多图并排对比：
 *      node capture_html_video.mjs --compare img1.png,img2.png [--labels "A,B"] --out compare.png
 *   7) 单源双比例 4K 代码封面：
 *      node capture_html_video.mjs <project_dir> --cover-4k [--page cover_4k.html] --out-dir out --name 片名 [--guides] [--check-dir work_checks]
 */

import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { spawn, spawnSync } from "node:child_process";
import { createRequire } from "node:module";
import { fileURLToPath, pathToFileURL } from "node:url";

const SCRIPT_DIR = path.dirname(fileURLToPath(import.meta.url));

const argv = process.argv.slice(2);
const hasFlag = (key) => argv.includes(`--${key}`);
const opt = (key, defVal = null) => {
  const idx = argv.indexOf(`--${key}`);
  if (idx < 0) return defVal;
  const nxt = argv[idx + 1];
  if (!nxt || nxt.startsWith("--")) return true;
  return nxt;
};

const batchJsonOpt = opt("batch-json", null);
const compareOpt = opt("compare", null);
const verifyMode = Boolean(opt("verify", false));
const stillsMode = opt("stills", null);
const cover4kMode = Boolean(opt("cover-4k", false));
const readcheckMode = Boolean(opt("readcheck", false));
const exportEventsOpt = opt("export-events", null);
const noGpuFlag = Boolean(opt("no-gpu", false)) || ["1", "true", "yes"].includes(String(process.env.SVS_DISABLE_GPU || "").toLowerCase());
const timeoutSecRaw = Number(opt("timeout-sec", 900));
const timeoutSec = Number.isFinite(timeoutSecRaw) && timeoutSecRaw > 0 ? timeoutSecRaw : 900;

if (!batchJsonOpt && !compareOpt && (!argv.length || argv[0].startsWith("-"))) {
  console.error(
    "Usage:\n  node capture_html_video.mjs <project_dir> [--page index.html] [--fps 30] [--dur SEC] [--size 1080x1920] [--out out.mp4]\n" +
      "    [--workers 1] [--film-grain 0] [--timeout-sec 900] [--no-gpu] [--export-events events.json]\n" +
      "  node capture_html_video.mjs <project_dir> --readcheck [--readcheck-out rc.json] [--readcheck-step 0.04]\n" +
      "  node capture_html_video.mjs <project_dir> --verify | --stills scenes | --cover-4k --out-dir out --name 片名\n" +
      "  node capture_html_video.mjs --batch-json <batch.json> | --compare a.png,b.png --out cmp.png"
  );
  process.exit(2);
}

const MIME_MAP = {
  ".html": "text/html; charset=utf-8",
  ".htm": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".mjs": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".webp": "image/webp",
  ".svg": "image/svg+xml",
  ".otf": "font/otf",
  ".ttf": "font/ttf",
  ".woff": "font/woff",
  ".woff2": "font/woff2",
  ".mp4": "video/mp4",
  ".webm": "video/webm",
  ".wav": "audio/wav",
  ".m4a": "audio/mp4",
  ".mp3": "audio/mpeg",
};

const FONT_ERR_RE = /OTS parsing error|Failed to decode downloaded font/i;

// 注入每个页面的 WebGL 上下文丢失监控：
// 1. 捕获阶段拦截 HTMLCanvasElement.prototype.getContext，确保离屏/未挂载 DOM 的 canvas 也能触发监听；
// 2. 捕获阶段监听 window 的 webglcontextlost / webglcontextrestored；
// 3. 发生非探测画布的上下文丢失立即置位 window.__SVS_GL_LOST = true，绝不静默产出全黑废片。
const WATCH_GL_LOST = `(() => {
  if (window.__SVS_WATCH_GL_INSTALLED) return;
  window.__SVS_WATCH_GL_INSTALLED = true;
  window.__SVS_GL_LOST = false;
  window.__SVS_GL_LOST_DETAIL = null;
  const watched = new WeakSet();
  const lostSet = new Set();
  const describe = (cv) => {
    if (!cv) return "canvas";
    return cv.id ? ("canvas#" + cv.id) : (cv.tagName ? cv.tagName.toLowerCase() : "canvas");
  };
  const markLost = (cv, reason) => {
    if (cv && (cv.__svsProbeCanvas || cv.__svsIntentionalDispose)) return;
    if (cv) lostSet.add(cv);
    window.__SVS_GL_LOST = true;
    window.__SVS_GL_LOST_DETAIL = describe(cv) + (reason ? (" (" + reason + ")") : "");
  };
  const markRestored = (cv) => {
    if (cv) lostSet.delete(cv);
    if (lostSet.size === 0) {
      window.__SVS_GL_LOST = false;
      window.__SVS_GL_LOST_DETAIL = null;
    } else {
      window.__SVS_GL_LOST_DETAIL = describe([...lostSet][0]);
    }
  };
  const attachCanvas = (cv) => {
    if (!cv || watched.has(cv) || typeof cv.addEventListener !== "function") return;
    watched.add(cv);
    cv.addEventListener("webglcontextlost", () => markLost(cv, "canvas_event"), true);
    cv.addEventListener("webglcontextrestored", () => markRestored(cv), true);
  };
  if (typeof HTMLCanvasElement !== "undefined" && HTMLCanvasElement.prototype && HTMLCanvasElement.prototype.getContext) {
    const origGetContext = HTMLCanvasElement.prototype.getContext;
    HTMLCanvasElement.prototype.getContext = function (type, attrs) {
      if (typeof type === "string" && /webgl/i.test(type)) {
        attachCanvas(this);
      }
      return origGetContext.apply(this, arguments);
    };
  }
  addEventListener("webglcontextlost", (ev) => markLost(ev && ev.target, "capture_event"), true);
  addEventListener("webglcontextrestored", (ev) => markRestored(ev && ev.target), true);
})();`;

const activeProcs = new Set();
const activeBrowsers = new Set();
const activeServers = new Set();
const activeTmpDirs = new Set();
let cleaningUp = false;

function cleanupSyncResources() {
  for (const proc of activeProcs) {
    try {
      proc.stdin?.destroy();
    } catch {}
    try {
      proc.kill("SIGKILL");
    } catch {}
  }
  activeProcs.clear();
  for (const srv of activeServers) {
    try {
      srv.close();
    } catch {}
  }
  activeServers.clear();
  for (const d of activeTmpDirs) {
    try {
      fs.rmSync(d, { recursive: true, force: true, maxRetries: 5, retryDelay: 50 });
    } catch {}
  }
  activeTmpDirs.clear();
}

async function cleanupAllResources() {
  if (cleaningUp) return;
  cleaningUp = true;
  cleanupSyncResources();
  const browsers = [...activeBrowsers];
  activeBrowsers.clear();
  await Promise.race([
    Promise.all(browsers.map((b) => b.close().catch(() => {}))),
    new Promise((r) => setTimeout(r, 4000)),
  ]);
}

process.on("exit", cleanupSyncResources);
for (const sig of ["SIGINT", "SIGTERM"]) {
  process.on(sig, async () => {
    await cleanupAllResources();
    process.exit(128 + (sig === "SIGINT" ? 2 : 15));
  });
}

function findChromeExecutable() {
  const envPath = process.env.SVS_CHROME_PATH;
  if (envPath && fs.existsSync(envPath)) return envPath;
  const cands = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
    "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe",
  ];
  for (const c of cands) {
    if (fs.existsSync(c)) return c;
  }
  return null;
}

function buildBrowserLaunchOptions(chromeBin, disableGpu) {
  const baseArgs = [
    "--no-sandbox",
    "--font-render-hinting=none",
    "--disable-lcd-text",
    "--force-color-profile=srgb",
  ];
  const gpuArgs =
    process.platform === "darwin"
      ? ["--use-angle=metal", "--enable-gpu", "--ignore-gpu-blocklist", ...baseArgs]
      : ["--enable-gpu", "--ignore-gpu-blocklist", ...baseArgs];
  const swArgs = [
    "--use-gl=angle",
    "--use-angle=swiftshader",
    "--enable-unsafe-swiftshader",
    "--ignore-gpu-blocklist",
    ...baseArgs,
  ];
  const gpuLaunchOpts = { headless: true, args: gpuArgs };
  const swLaunchOpts = { headless: true, args: swArgs };
  if (chromeBin) {
    gpuLaunchOpts.executablePath = chromeBin;
    swLaunchOpts.executablePath = chromeBin;
  }
  return { gpuLaunchOpts, swLaunchOpts, preferGpu: !disableGpu };
}

let gpuModeLogged = false;
async function launchChromiumWithFallback(pw, chromeBin, disableGpu) {
  const { gpuLaunchOpts, swLaunchOpts, preferGpu } = buildBrowserLaunchOptions(chromeBin, disableGpu);
  let browser = null;
  let gpuMode = "swiftshader";
  if (!preferGpu) {
    browser = await pw.chromium.launch(swLaunchOpts);
    gpuMode = "swiftshader";
  } else {
    try {
      browser = await pw.chromium.launch(gpuLaunchOpts);
      gpuMode = process.platform === "darwin" ? "metal" : "gpu";
    } catch (err) {
      console.error(`[capture_html] GPU launch failed (${String(err).split("\n")[0]}), falling back to SwiftShader.`);
      browser = await pw.chromium.launch(swLaunchOpts);
      gpuMode = "swiftshader_fallback";
    }
  }
  activeBrowsers.add(browser);
  return { browser, gpuMode };
}

async function logGpuCapabilitiesOnce(page, gpuMode) {
  if (gpuModeLogged) return;
  gpuModeLogged = true;
  try {
    const info = await page.evaluate(() => {
      const c = document.createElement("canvas");
      c.__svsProbeCanvas = true;
      const g2 = c.getContext("webgl2");
      const g = g2 || c.getContext("webgl");
      if (!g) return { webgl2: false, webgl: false, renderer: "none" };
      const dbg = g.getExtension("WEBGL_debug_renderer_info");
      const renderer = dbg ? String(g.getParameter(dbg.UNMASKED_RENDERER_WEBGL) || "") : String(g.getParameter(g.RENDERER) || "");
      g.getExtension("WEBGL_lose_context")?.loseContext();
      return { webgl2: Boolean(g2), webgl: true, renderer };
    });
    const isSoft = /swiftshader|llvmpipe|software/i.test(info.renderer || "");
    const effective = isSoft ? "swiftshader" : gpuMode;
    console.error(
      `[capture_html] GPU/WebGL2 mode=${effective} (requested=${gpuMode}, webgl2=${info.webgl2}, renderer=${info.renderer || "unknown"})`
    );
  } catch {
    console.error(`[capture_html] GPU/WebGL2 mode=${gpuMode} (probe skipped)`);
  }
}

async function loadBrowserLib(seedDir) {
  const pkgNames = ["playwright-core", "playwright"];
  const searchDirs = [
    ...(seedDir ? [seedDir] : []),
    ...(process.env.SVS_PLAYWRIGHT_DIR ? [process.env.SVS_PLAYWRIGHT_DIR] : []),
    path.join(os.homedir(), ".short-video-studio", "node_tools"),
  ];
  for (const baseDir of searchDirs) {
    const pkgJson = path.join(baseDir, "package.json");
    const modBase = path.join(baseDir, "node_modules");
    if (!fs.existsSync(modBase)) continue;
    try {
      const req = createRequire(fs.existsSync(pkgJson) ? pkgJson : path.join(modBase, "_anchor.js"));
      for (const name of pkgNames) {
        try {
          const resolved = req.resolve(name);
          const mod = await import(pathToFileURL(resolved).href);
          return mod.default || mod;
        } catch {}
      }
    } catch {}
  }
  for (const name of pkgNames) {
    try {
      const mod = await import(name);
      return mod.default || mod;
    } catch {}
  }
  return null;
}

function startStaticServer(projectDir, defaultPage) {
  const server = http.createServer((req, res) => {
    let rawUrl = "/";
    try {
      rawUrl = decodeURIComponent((req.url || "/").split("?")[0]);
    } catch {
      res.writeHead(400);
      res.end("Bad Request");
      return;
    }
    if (rawUrl === "/favicon.ico") {
      res.writeHead(204);
      res.end();
      return;
    }
    const relPath = rawUrl === "/" ? defaultPage : rawUrl.replace(/^\/+/, "");
    const filePath = path.resolve(projectDir, relPath);
    if (
      !(filePath === projectDir || filePath.startsWith(projectDir + path.sep)) ||
      !fs.existsSync(filePath) ||
      fs.statSync(filePath).isDirectory()
    ) {
      res.writeHead(404);
      res.end("Not Found");
      return;
    }
    const ext = path.extname(filePath).toLowerCase();
    res.writeHead(200, { "Content-Type": MIME_MAP[ext] || "application/octet-stream" });
    fs.createReadStream(filePath).pipe(res);
  });
  activeServers.add(server);
  server.on("close", () => activeServers.delete(server));
  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => resolve({ server, port: server.address().port }));
  });
}

async function openReadyPage(browser, port, pageName, W, H, scale = 1, queryStr = "", { gpuMode = "metal", watchGl = true } = {}) {
  const context = await browser.newContext({
    viewport: { width: W, height: H },
    deviceScaleFactor: scale,
  });
  const page = await context.newPage();
  if (watchGl) {
    await page.addInitScript(WATCH_GL_LOST);
  }
  const errors = [];
  page.on("pageerror", (err) => errors.push(`pageerror: ${String(err)}`));
  page.on("console", (msg) => {
    const txt = msg.text();
    if (msg.type() === "error" || FONT_ERR_RE.test(txt)) {
      errors.push(`console.${msg.type()}: ${txt}`);
    }
  });
  page.on("requestfailed", (req) => {
    const rUrl = req.url();
    if (rUrl.startsWith(`http://127.0.0.1:${port}`)) {
      errors.push(`requestfailed: ${rUrl} (${req.failure()?.errorText || "unknown"})`);
    }
  });
  page.on("response", (res) => {
    const rUrl = res.url();
    if (res.status() >= 400 && rUrl.startsWith(`http://127.0.0.1:${port}`) && !rUrl.endsWith("/favicon.ico")) {
      errors.push(`http ${res.status()}: ${rUrl}`);
    }
  });

  const qParts = ["render=1", String(queryStr || "").trim()].filter(Boolean);
  const targetUrl = `http://127.0.0.1:${port}/${pageName.replace(/^\/+/, "")}?${qParts.join("&")}`;
  await page.goto(targetUrl, { waitUntil: "domcontentloaded", timeout: 60000 });
  const expectsCustomReady = await page.evaluate(() => {
    const hasCustomScript = Boolean(
      document.querySelector('script[src*="stage_clock"], script[src*="visual_kit"], script[src*="gsap"], script[src*="lottie"], script[src*="stage_contract"]')
    );
    const hasHook =
      typeof window.seek === "function" ||
      typeof window.render === "function" ||
      typeof window.TEXTS === "function" ||
      Boolean(window.OPUSCAR_META) ||
      Boolean(window.__timelines && window.__timelines.main) ||
      window.READY === true;
    return hasCustomScript || hasHook;
  });

  if (expectsCustomReady) {
    await page.waitForFunction(
      () => {
        const hasSeek =
          typeof window.seek === "function" ||
          typeof window.render === "function" ||
          (window.__timelines && window.__timelines.main && typeof window.__timelines.main.seek === "function");
        return Boolean(hasSeek && window.READY === true);
      },
      null,
      { timeout: 60000 }
    );
  } else {
    // Plain HTML file without window.READY/window.seek: give inline scripts up to 1.5s, otherwise install deterministic shim
    try {
      await page.waitForFunction(
        () => {
          const hasSeek =
            typeof window.seek === "function" ||
            typeof window.render === "function" ||
            (window.__timelines && window.__timelines.main && typeof window.__timelines.main.seek === "function");
          return Boolean(hasSeek && window.READY === true);
        },
        null,
        { timeout: 1500 }
      );
    } catch {
      await page.evaluate(() => {
        const hasSeek =
          typeof window.seek === "function" ||
          typeof window.render === "function" ||
          (window.__timelines && window.__timelines.main && typeof window.__timelines.main.seek === "function");
        if (!hasSeek || window.READY !== true) {
          window.__SVS_PLAIN_SHIM = true;
          const urlParams = new URLSearchParams(window.location.search || "");
          const shimDur = Number(urlParams.get("dur") || urlParams.get("duration") || window.DUR || 5) || 5;
          const shimFps = Number(urlParams.get("fps") || 30) || 30;
          window.__SVS_STAGE_META = window.__SVS_STAGE_META || {
            width: window.innerWidth || 1080,
            height: window.innerHeight || 1920,
            fps: shimFps,
            duration: shimDur,
            scenes: [],
          };
          const userSeek = typeof window.seek === "function" ? window.seek : typeof window.render === "function" ? window.render : null;
          window.seek = async function (tSec, ft) {
            const tVal = Math.max(0, Number(tSec) || 0);
            const tMs = tVal * 1000;
            if (document.fonts && document.fonts.ready) {
              await document.fonts.ready.catch(() => {});
            }
            if (typeof document.getAnimations === "function") {
              for (const anim of document.getAnimations()) {
                try {
                  if (anim.playState === "running" || anim.playState === "pending") {
                    anim.pause();
                  }
                  anim.currentTime = tMs;
                } catch {}
              }
            }
            document.documentElement.style.setProperty("--svs-t", String(tVal));
            if (userSeek) {
              await userSeek(tVal, ft);
            } else if (typeof window.onSeek === "function") {
              await window.onSeek(tVal, ft);
            }
            void (document.body && document.body.offsetHeight);
          };
          window.READY = true;
        }
      });
    }
  }

  await logGpuCapabilitiesOnce(page, gpuMode);

  await page.evaluate(async () => {
    if (document.fonts && document.fonts.ready) {
      await document.fonts.ready.catch(() => {});
    }
    window.__SVS_FONTS_READY = true;
  }).catch(() => {});

  const pageMeta = await page.evaluate(() => {
    const m = window.__SVS_STAGE_META || {};
    const om = window.OPUSCAR_META && typeof window.OPUSCAR_META === "object" ? window.OPUSCAR_META : null;
    return {
      width: Number(m.width || window.innerWidth || 1080),
      height: Number(m.height || window.innerHeight || 1920),
      fps: Number(m.fps || 30),
      duration: Number(m.duration || window.DUR || 3),
      scenes: Array.isArray(m.scenes) ? m.scenes : [],
      plainShim: Boolean(window.__SVS_PLAIN_SHIM),
      opuscarMeta: om,
      glLost: Boolean(window.__SVS_GL_LOST),
      glLostDetail: window.__SVS_GL_LOST_DETAIL || null,
    };
  });
  const plainShim = Boolean(pageMeta.plainShim);
  const meta = {
    width: pageMeta.width,
    height: pageMeta.height,
    fps: pageMeta.fps,
    duration: pageMeta.duration,
    scenes: pageMeta.scenes,
    opuscar_meta: pageMeta.opuscarMeta,
  };
  return {
    context,
    page,
    errors,
    meta,
    plainShim,
    glLost: pageMeta.glLost,
    glLostDetail: pageMeta.glLostDetail,
  };
}

async function checkGlLost(page) {
  return await page.evaluate(() => ({
    glLost: Boolean(window.__SVS_GL_LOST),
    glLostDetail: window.__SVS_GL_LOST_DETAIL || null,
  }));
}

async function seekPage(page, t, frameCenterT = null) {
  return await page.evaluate(
    async ([curT, ft]) => {
      if (!window.__SVS_FONTS_READY && document.fonts && document.fonts.ready) {
        await document.fonts.ready.catch(() => {});
        window.__SVS_FONTS_READY = true;
      }
      if (typeof window.seek === "function") {
        await window.seek(curT, ft);
      } else if (typeof window.render === "function") {
        await window.render(curT);
      } else if (window.__timelines && window.__timelines.main) {
        window.__timelines.main.seek(curT);
      }
      const rawImgs = document.images;
      if (rawImgs && rawImgs.length > 0) {
        const pending = [];
        for (let i = 0; i < rawImgs.length; i++) {
          const im = rawImgs[i];
          if (!im.complete) pending.push(im.decode().catch(() => {}));
        }
        if (pending.length > 0) await Promise.all(pending);
      }
      void (document.body && document.body.offsetHeight);
      await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
      return {
        glLost: Boolean(window.__SVS_GL_LOST),
        glLostDetail: window.__SVS_GL_LOST_DETAIL || null,
      };
    },
    [t, frameCenterT === null ? t : frameCenterT]
  );
}

async function readAndWritePageEvents(page, outJsonPath, effDur, meta, { scanIfEmpty = false } = {}) {
  const readEv = async () =>
    await page.evaluate(() => {
      const raw = Array.isArray(window.EV) ? window.EV : [];
      const durVal = Number(window.DUR || 0) || null;
      const om = window.OPUSCAR_META && typeof window.OPUSCAR_META === "object" ? window.OPUSCAR_META : null;
      return {
        events: raw.map((item) => (item && typeof item === "object" ? { ...item } : item)),
        dur: durVal,
        opuscar_meta: om,
      };
    });

  let payload = await readEv();
  if (scanIfEmpty && payload.events.length === 0 && effDur > 0) {
    const steps = Math.min(60, Math.max(4, Math.ceil(effDur / 0.1)));
    for (let i = 0; i <= steps; i++) {
      const t = Number(((i / steps) * effDur).toFixed(4));
      await seekPage(page, t, t);
    }
    payload = await readEv();
  }

  const sortedEvents = [...payload.events].sort((a, b) => {
    const ta = a && typeof a.t === "number" ? a.t : 0;
    const tb = b && typeof b.t === "number" ? b.t : 0;
    return ta - tb;
  });

  const doc = {
    events: sortedEvents,
    dur: Number(payload.dur || effDur || meta.duration || 0),
    meta: {
      width: meta.width,
      height: meta.height,
      fps: meta.fps,
      duration: Number(payload.dur || effDur || meta.duration || 0),
      ...(payload.opuscar_meta || meta.opuscar_meta || {}),
    },
  };
  fs.mkdirSync(path.dirname(outJsonPath), { recursive: true });
  fs.writeFileSync(outJsonPath, JSON.stringify(doc, null, 2), "utf-8");
  return doc;
}

let _diffCtx = null;
let _diffPage = null;

async function diffPngBuffers(browser, bufA, bufB) {
  if (!_diffPage || _diffPage.isClosed()) {
    _diffCtx = await browser.newContext({ viewport: { width: 128, height: 128 } });
    _diffPage = await _diffCtx.newPage();
  }
  return await _diffPage.evaluate(
    async ([b64A, b64B]) => {
      const load = (s) =>
        new Promise((resolve) => {
          const im = new Image();
          im.onload = () => resolve(im);
          im.src = "data:image/png;base64," + s;
        });
      const [imA, imB] = await Promise.all([load(b64A), load(b64B)]);
      const cv = new OffscreenCanvas(imA.width, imA.height);
      const g = cv.getContext("2d", { willReadFrequently: true });
      g.drawImage(imA, 0, 0);
      const da = g.getImageData(0, 0, imA.width, imA.height).data;
      g.clearRect(0, 0, imA.width, imA.height);
      g.drawImage(imB, 0, 0);
      const db = g.getImageData(0, 0, imA.width, imA.height).data;
      let maxDiff = 0;
      let diffCount = 0;
      let x0 = 1e9, y0 = 1e9, x1 = -1, y1 = -1;
      for (let i = 0; i < da.length; i += 4) {
        const d = Math.max(Math.abs(da[i] - db[i]), Math.abs(da[i + 1] - db[i + 1]), Math.abs(da[i + 2] - db[i + 2]));
        if (d > 0) {
          diffCount += 1;
          const px = (i / 4) % imA.width;
          const py = Math.floor(i / 4 / imA.width);
          if (px < x0) x0 = px;
          if (py < y0) y0 = py;
          if (px > x1) x1 = px;
          if (py > y1) y1 = py;
        }
        if (d > maxDiff) maxDiff = d;
      }
      return {
        maxDiff,
        diffCount,
        totalPixels: da.length / 4,
        box: diffCount > 0 ? [x0, y0, x1 - x0 + 1, y1 - y0 + 1] : null,
      };
    },
    [bufA.toString("base64"), bufB.toString("base64")]
  );
}

function resolveFfmpegBin() {
  const envBin = (process.env.FFMPEG_BIN || "").trim();
  if (envBin) return envBin;
  const binName = process.platform === "win32" ? "ffmpeg.exe" : "ffmpeg";
  const vendorCand = path.resolve(SCRIPT_DIR, "..", "vendor", "bin", binName);
  if (fs.existsSync(vendorCand)) {
    const chk = spawnSync(vendorCand, ["-version"], { timeout: 5000, stdio: "ignore" });
    if (chk.status === 0) return vendorCand;
  }
  return "ffmpeg";
}

function measureSmokePixels(mp4File, frameCount) {
  const ffmpegBin = resolveFfmpegBin();
  const probe = spawnSync(
    ffmpegBin,
    ["-v", "error", "-i", mp4File, "-vf", "scale=64:64,format=gray", "-f", "rawvideo", "-"],
    { maxBuffer: 64 * 1024 * 1024 }
  );
  if (probe.status !== 0 || !probe.stdout || !probe.stdout.length) {
    return { nonBlackFrames: 0, meanLumas: [] };
  }
  const buf = probe.stdout;
  const pxPerFrame = 64 * 64;
  const actualFrames = Math.floor(buf.length / pxPerFrame);
  const meanLumas = [];
  let nonBlackFrames = 0;
  for (let i = 0; i < Math.min(actualFrames, frameCount); i++) {
    let sum = 0;
    const base = i * pxPerFrame;
    for (let k = 0; k < pxPerFrame; k++) sum += buf[base + k];
    const mean = sum / pxPerFrame;
    meanLumas.push(Number(mean.toFixed(2)));
    if (mean >= 4.0) nonBlackFrames += 1;
  }
  return { nonBlackFrames, meanLumas };
}

function buildFfmpegArgs({ fps, blurN, smokeCheckpoints, alpha, filmGrain, outPath }) {
  const vfList = [];
  if (blurN > 1 && !smokeCheckpoints) {
    vfList.push(`tmix=frames=${blurN}`, `select='eq(mod(n\\,${blurN})\\,${blurN - 1})'`, `setpts=N/${fps}/TB`);
  }
  if (alpha) {
    vfList.push("format=argb");
  } else {
    // 严格锁定 BT.709 TV Range（避免 MJPEG 解码默认 Full Range 污染色彩空间）
    vfList.push("scale=out_color_matrix=bt709:out_range=tv", "format=yuv420p");
    if (filmGrain > 0) {
      vfList.push(`noise=c0s=${filmGrain}:allf=t`, "format=yuv420p");
    }
    vfList.push("setparams=range=tv:colorspace=bt709:color_primaries=bt709:color_trc=bt709");
  }
  const codecArgs = alpha
    ? ["-c:v", "qtrle", "-pix_fmt", "argb"]
    : [
        "-c:v", "libx264", "-preset", "medium", "-crf", "18",
        "-pix_fmt", "yuv420p",
        "-color_range", "tv",
        "-colorspace", "bt709",
        "-color_primaries", "bt709",
        "-color_trc", "bt709",
      ];

  return [
    "-v", "error", "-y",
    "-f", "image2pipe", "-framerate", String(smokeCheckpoints ? fps : fps * blurN), "-i", "-",
    "-vf", vfList.join(","),
    "-fps_mode", "cfr",
    "-r", String(fps),
    ...codecArgs,
    "-movflags", "+faststart", "-an",
    outPath,
  ];
}

function normalizeTask(raw) {
  const projectDir = path.resolve(String(raw.projectDir || raw.project_dir));
  const pageName = String(raw.page || "index.html");
  const fps = Math.max(1, Number(raw.fps || 30) || 30);
  const sizeStr = String(raw.size || "1080x1920");
  const [W, H] = sizeStr.split("x").map((n) => Math.max(2, Number(n) || 0));
  if (W % 2 !== 0 || H % 2 !== 0) {
    throw new Error(`Width and height must be even, got ${W}x${H}`);
  }
  const outOpt = String(raw.out || path.join(projectDir, "out", raw.alpha ? "code_render.mov" : "code_render.mp4"));
  const outPath = path.isAbsolute(outOpt) ? outOpt : path.resolve(process.cwd(), outOpt);
  const isMov = path.extname(outPath).toLowerCase() === ".mov";
  const alpha = raw.alpha === true || isMov;
  if (alpha && !isMov) throw new Error("Alpha output requires a .mov file");
  const durOpt = raw.dur !== undefined && raw.dur !== null ? Number(raw.dur) : null;
  const fromSec = raw.from !== undefined && raw.from !== null ? Math.max(0, Number(raw.from)) : null;
  const toSec = raw.to !== undefined && raw.to !== null ? Math.max(0, Number(raw.to)) : null;
  const startFrame = Math.max(0, Number(raw.start || 0) || 0);
  const framesOpt = raw.frames !== undefined && raw.frames !== null ? Number(raw.frames) : null;
  const blurN = Math.max(1, Number(raw.blur || 1) || 1);
  const shutter = Math.max(0.1, Math.min(1.0, Number(raw.shutter || 0.5) || 0.5));
  const queryStr = String(raw.query || "");
  const useJpeg = Boolean(raw.jpeg);
  const workersRaw = Number(raw.workers || 1);
  const workers = Number.isFinite(workersRaw) ? Math.max(1, Math.floor(workersRaw)) : 1;
  const filmGrainRaw = Number(raw.filmGrain ?? raw.film_grain ?? 0);
  const filmGrain = Number.isFinite(filmGrainRaw) && filmGrainRaw > 0 ? Math.min(30, filmGrainRaw) : 0;
  const exportEventsRaw = raw.exportEvents || raw.export_events || null;
  const exportEventsPath = exportEventsRaw
    ? path.isAbsolute(String(exportEventsRaw))
      ? String(exportEventsRaw)
      : path.resolve(process.cwd(), String(exportEventsRaw))
    : null;
  const smokeOpt = raw.smokeJson || raw.smoke_json || null;
  const smokePath = smokeOpt
    ? path.isAbsolute(String(smokeOpt))
      ? String(smokeOpt)
      : path.resolve(process.cwd(), String(smokeOpt))
    : null;
  return {
    projectDir,
    pageName,
    fps,
    W,
    H,
    outPath,
    durOpt,
    fromSec,
    toSec,
    startFrame,
    framesOpt,
    blurN,
    shutter,
    queryStr,
    alpha,
    useJpeg,
    workers,
    filmGrain,
    exportEventsPath,
    smokePath,
    smokeCheckpoints: Boolean(raw.smokeCheckpoints),
  };
}

async function captureFrameSlice({
  browser,
  port,
  pageName,
  W,
  H,
  queryStr,
  gpuMode,
  fps,
  effDur,
  sliceStartFrame,
  sliceCount,
  blurN,
  shutter,
  alpha,
  useJpeg,
  jpegQuality,
  filmGrain,
  outPath,
  abortState,
  checkpoints = null,
  smokeCheckpoints = false,
  exportEventsPath = null,
}) {
  const errors = [];
  let ff = null;
  let ffClosed = false;
  let context = null;
  let framesRendered = 0;

  try {
    const opened = await openReadyPage(browser, port, pageName, W, H, 1, queryStr, { gpuMode, watchGl: true });
    context = opened.context;
    const page = opened.page;
    errors.push(...opened.errors);
    if (opened.glLost) {
      const msg = `webgl_context_lost: before first frame (${opened.glLostDetail || "canvas"})`;
      errors.push(msg);
      if (abortState) abortState.reason ??= msg;
      return { ok: false, framesRendered: 0, errors };
    }

    const ffmpegBin = resolveFfmpegBin();
    fs.mkdirSync(path.dirname(outPath), { recursive: true });
    const ffArgs = buildFfmpegArgs({ fps, blurN, smokeCheckpoints, alpha, filmGrain, outPath });
    ff = spawn(ffmpegBin, ffArgs, { stdio: ["pipe", "pipe", "pipe"] });
    activeProcs.add(ff);

    let ffStderr = "";
    const ffClosePromise = new Promise((res) => {
      ff.on("close", (code) => {
        ffClosed = true;
        activeProcs.delete(ff);
        res(code);
      });
    });
    ff.on("error", (err) => {
      ffClosed = true;
      activeProcs.delete(ff);
      errors.push(`ffmpeg_spawn_error: ${String(err)}`);
    });
    ff.stdin.on("error", (err) => {
      if (err && err.code !== "EPIPE") errors.push(`ffmpeg_stdin_error: ${String(err)}`);
    });
    ff.stderr.on("data", (d) => {
      ffStderr += d.toString();
    });

    const animMode = opened.plainShim ? "allow" : "disabled";
    const shotOpts =
      useJpeg && !alpha
        ? { type: "jpeg", quality: jpegQuality, animations: animMode }
        : { type: "png", animations: animMode, omitBackground: alpha };
    const effectiveBlur = smokeCheckpoints ? 1 : blurN;

    for (let idx = 0; idx < sliceCount; idx++) {
      if (ffClosed || errors.length > 0 || (abortState && abortState.reason)) break;
      const frameCenterT = checkpoints ? checkpoints[idx] : (sliceStartFrame + idx) / fps;
      for (let sub = 0; sub < effectiveBlur; sub++) {
        const subOff = effectiveBlur > 1 ? ((sub + 0.5) / effectiveBlur - 0.5) * (shutter / fps) : 0;
        const subT = Math.max(0, Math.min(effDur, frameCenterT + subOff));
        const seekRes = await seekPage(page, subT, frameCenterT);
        if (seekRes && seekRes.glLost) {
          const msg = `webgl_context_lost: at t=${subT.toFixed(3)}s (${seekRes.glLostDetail || "canvas"})`;
          errors.push(msg);
          if (abortState) abortState.reason ??= msg;
          break;
        }
        if (ffClosed) break;
        const buf = await page.screenshot(shotOpts);
        if (ffClosed) break;
        if (!ff.stdin.write(buf)) {
          await new Promise((res) => {
            const onDrain = () => {
              ff.off("close", onClose);
              res();
            };
            const onClose = () => {
              ff.stdin.off("drain", onDrain);
              res();
            };
            ff.stdin.once("drain", onDrain);
            ff.once("close", onClose);
          });
        }
      }
      if (errors.length > 0 || (abortState && abortState.reason)) break;
      framesRendered += 1;
      if (opened.errors.length > 0) errors.push(...opened.errors.splice(0));
    }

    if (errors.length === 0 && !(abortState && abortState.reason)) {
      const postGl = await checkGlLost(page);
      if (postGl.glLost) {
        const msg = `webgl_context_lost: after last frame (${postGl.glLostDetail || "canvas"})`;
        errors.push(msg);
        if (abortState) abortState.reason ??= msg;
      }
    }

    if (exportEventsPath && errors.length === 0 && !(abortState && abortState.reason)) {
      await readAndWritePageEvents(page, exportEventsPath, effDur, opened.meta, { scanIfEmpty: false });
    }

    if (!ffClosed && ff.stdin.writable) ff.stdin.end();
    const ffExit = await ffClosePromise;
    if (ffExit !== 0 && !(abortState && abortState.reason)) {
      errors.push(`ffmpeg exit=${ffExit}: ${ffStderr.slice(-400)}`);
    }
  } catch (exc) {
    const msg = `capture_exception: ${String(exc)}`;
    errors.push(msg);
    if (abortState) abortState.reason ??= msg;
  } finally {
    if (ff && !ffClosed) {
      try {
        ff.stdin.destroy();
      } catch {}
      try {
        ff.kill("SIGKILL");
      } catch {}
      activeProcs.delete(ff);
    }
    if (context) await context.close().catch(() => {});
  }

  return { ok: errors.length === 0 && framesRendered === sliceCount, framesRendered, errors };
}

async function captureSingleTask(browser, task, chromeBin, gpuMode) {
  const {
    projectDir,
    pageName,
    fps,
    W,
    H,
    outPath,
    durOpt,
    fromSec,
    toSec,
    startFrame,
    framesOpt,
    blurN,
    shutter,
    queryStr,
    alpha,
    useJpeg,
    workers,
    filmGrain,
    exportEventsPath,
    smokePath,
    smokeCheckpoints,
  } = task;
  const { server, port } = await startStaticServer(projectDir, pageName);
  const errors = [];
  let framesRendered = 0;
  let totalFrames = 0;
  let checkpoints = null;
  let segDir = null;
  const tStart = Date.now();

  try {
    let effWorkers = workers;
    if (alpha && workers > 1) {
      console.error("[capture_html] --alpha requires PNG/qtrle argb; falling back to single worker (--workers 1).");
      effWorkers = 1;
    }

    // 探测页面时长与元信息（多 Worker 时顺便做首帧 GL 预检与 events 导出）
    const probeOpened = await openReadyPage(browser, port, pageName, W, H, 1, queryStr, { gpuMode, watchGl: true });
    let probeMeta = probeOpened.meta;
    errors.push(...probeOpened.errors);
    const probeGlLost = probeOpened.glLost;
    const probeGlDetail = probeOpened.glLostDetail;

    const effDur = Number(durOpt || probeMeta.duration || 3.0);
    const segStartFrame = fromSec !== null ? Math.round(fromSec * fps) : startFrame;
    const segEndFrame =
      toSec !== null ? Math.min(Math.round(effDur * fps), Math.round(toSec * fps)) : Math.round(effDur * fps);
    totalFrames = framesOpt ? Math.max(1, Number(framesOpt)) : Math.max(1, segEndFrame - segStartFrame);

    if (smokeCheckpoints) {
      const lastFrame = Math.max(0, Math.round(effDur * fps) - 1);
      checkpoints = [...new Set([0, Math.floor(lastFrame / 2), lastFrame])].map((f) => f / fps);
      totalFrames = checkpoints.length;
      effWorkers = 1;
    }

    if (probeGlLost) {
      errors.push(`webgl_context_lost: before render start (${probeGlDetail || "canvas"})`);
      await probeOpened.context.close().catch(() => {});
    } else if (effWorkers > 1 && totalFrames >= 2 && !alpha) {
      // 多 Worker 分片并行渲染路径
      if (exportEventsPath) {
        const s0 = await seekPage(probeOpened.page, 0, 0);
        if (s0 && s0.glLost) {
          errors.push(`webgl_context_lost: during events probe (${s0.glLostDetail || "canvas"})`);
        } else {
          await readAndWritePageEvents(probeOpened.page, exportEventsPath, effDur, probeMeta, { scanIfEmpty: true });
        }
      }
      await probeOpened.context.close().catch(() => {});

      if (errors.length === 0) {
        fs.mkdirSync(path.dirname(outPath), { recursive: true });
        segDir = fs.mkdtempSync(path.join(path.dirname(outPath), ".svs_segs_"));
        activeTmpDirs.add(segDir);

        const actualWorkers = Math.min(effWorkers, totalFrames);
        const perWorker = Math.ceil(totalFrames / actualWorkers);
        const slices = [];
        for (let w = 0; w < actualWorkers; w++) {
          const offset = w * perWorker;
          const end = Math.min(totalFrames, offset + perWorker);
          if (offset < end) {
            slices.push({
              idx: w,
              sliceStartFrame: segStartFrame + offset,
              sliceCount: end - offset,
              segPath: path.join(segDir, `seg_${String(w).padStart(3, "0")}.mp4`),
            });
          }
        }

        const abortState = { reason: null };
        const sliceResults = await Promise.all(
          slices.map((sl) =>
            captureFrameSlice({
              browser,
              port,
              pageName,
              W,
              H,
              queryStr,
              gpuMode,
              fps,
              effDur,
              sliceStartFrame: sl.sliceStartFrame,
              sliceCount: sl.sliceCount,
              blurN,
              shutter,
              alpha: false,
              useJpeg: true,
              jpegQuality: 95,
              filmGrain,
              outPath: sl.segPath,
              abortState,
              smokeCheckpoints: false,
            })
          )
        );

        for (const r of sliceResults) {
          framesRendered += r.framesRendered;
          if (r.errors.length > 0) errors.push(...r.errors);
        }
        if (abortState.reason && !errors.includes(abortState.reason)) {
          errors.push(abortState.reason);
        }

        if (errors.length === 0 && framesRendered === totalFrames) {
          const listPath = path.join(segDir, "list.txt");
          const listBody = slices.map((sl) => `file '${path.basename(sl.segPath)}'`).join("\n") + "\n";
          fs.writeFileSync(listPath, listBody, "utf-8");
          const mergedTmp = path.join(segDir, "merged.mp4");
          const ffmpegBin = resolveFfmpegBin();
          const cat = spawnSync(
            ffmpegBin,
            ["-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", listPath, "-c", "copy", "-movflags", "+faststart", mergedTmp],
            { cwd: segDir, encoding: "utf-8" }
          );
          if (cat.status !== 0 || !fs.existsSync(mergedTmp)) {
            errors.push(`ffmpeg_concat_failed: exit=${cat.status} ${(cat.stderr || "").slice(-400)}`);
          } else {
            fs.copyFileSync(mergedTmp, outPath);
          }
        }
      }
    } else {
      // 单 Worker 经典路径（直接复用探测页避免重复加载）
      const page = probeOpened.page;
      const context = probeOpened.context;
      let ff = null;
      let ffClosed = false;
      try {
        if (errors.length === 0) {
          const ffmpegBin = resolveFfmpegBin();
          fs.mkdirSync(path.dirname(outPath), { recursive: true });
          const ffArgs = buildFfmpegArgs({ fps, blurN, smokeCheckpoints, alpha, filmGrain, outPath });
          ff = spawn(ffmpegBin, ffArgs, { stdio: ["pipe", "pipe", "pipe"] });
          activeProcs.add(ff);

          let ffStderr = "";
          const ffClosePromise = new Promise((res) => {
            ff.on("close", (code) => {
              ffClosed = true;
              activeProcs.delete(ff);
              res(code);
            });
          });
          ff.on("error", (err) => {
            ffClosed = true;
            activeProcs.delete(ff);
            errors.push(`ffmpeg_spawn_error: ${String(err)}`);
          });
          ff.stdin.on("error", (err) => {
            if (err && err.code !== "EPIPE") errors.push(`ffmpeg_stdin_error: ${String(err)}`);
          });
          ff.stderr.on("data", (d) => {
            ffStderr += d.toString();
          });

          const animMode = probeOpened.plainShim ? "allow" : "disabled";
          const shotOpts =
            useJpeg && !alpha
              ? { type: "jpeg", quality: 96, animations: animMode }
              : { type: "png", animations: animMode, omitBackground: alpha };
          const effectiveBlur = smokeCheckpoints ? 1 : blurN;

          for (let idx = 0; idx < totalFrames; idx++) {
            if (ffClosed || errors.length > 0) break;
            const frameCenterT = checkpoints ? checkpoints[idx] : (segStartFrame + idx) / fps;
            for (let sub = 0; sub < effectiveBlur; sub++) {
              const subOff = effectiveBlur > 1 ? ((sub + 0.5) / effectiveBlur - 0.5) * (shutter / fps) : 0;
              const subT = Math.max(0, Math.min(effDur, frameCenterT + subOff));
              const seekRes = await seekPage(page, subT, frameCenterT);
              if (seekRes && seekRes.glLost) {
                errors.push(`webgl_context_lost: at t=${subT.toFixed(3)}s (${seekRes.glLostDetail || "canvas"})`);
                break;
              }
              if (ffClosed) break;
              const buf = await page.screenshot(shotOpts);
              if (ffClosed) break;
              if (!ff.stdin.write(buf)) {
                await new Promise((res) => {
                  const onDrain = () => {
                    ff.off("close", onClose);
                    res();
                  };
                  const onClose = () => {
                    ff.stdin.off("drain", onDrain);
                    res();
                  };
                  ff.stdin.once("drain", onDrain);
                  ff.once("close", onClose);
                });
              }
            }
            if (errors.length > 0) break;
            framesRendered += 1;
            if (probeOpened.errors.length > 0) errors.push(...probeOpened.errors.splice(0));
          }

          if (errors.length === 0) {
            const postGl = await checkGlLost(page);
            if (postGl.glLost) {
              errors.push(`webgl_context_lost: after last frame (${postGl.glLostDetail || "canvas"})`);
            }
          }

          if (exportEventsPath && errors.length === 0) {
            await readAndWritePageEvents(page, exportEventsPath, effDur, probeMeta, { scanIfEmpty: false });
          }

          if (!ffClosed && ff.stdin.writable) ff.stdin.end();
          const ffExit = await ffClosePromise;
          if (ffExit !== 0) errors.push(`ffmpeg exit=${ffExit}: ${ffStderr.slice(-400)}`);
        }
      } finally {
        if (ff && !ffClosed) {
          try {
            ff.stdin.destroy();
          } catch {}
          try {
            ff.kill("SIGKILL");
          } catch {}
          activeProcs.delete(ff);
        }
        await context.close().catch(() => {});
      }
    }
  } catch (exc) {
    errors.push(`capture_exception: ${String(exc)}`);
  } finally {
    if (segDir) {
      try {
        fs.rmSync(segDir, { recursive: true, force: true, maxRetries: 5, retryDelay: 50 });
      } catch {}
      activeTmpDirs.delete(segDir);
    }
    server.close();
  }

  // 若因 WebGL 上下文丢失失败，删除可能残留的黑屏废片
  if (errors.some((e) => e.startsWith("webgl_context_lost")) && fs.existsSync(outPath)) {
    try {
      fs.unlinkSync(outPath);
    } catch {}
  }

  const elapsedMs = Date.now() - tStart;
  const avgMsPerFrame = framesRendered > 0 ? Number((elapsedMs / framesRendered).toFixed(1)) : 0;

  if (smokePath) {
    const pxRes = fs.existsSync(outPath) ? measureSmokePixels(outPath, framesRendered) : { nonBlackFrames: 0, meanLumas: [] };
    const smokeReport = {
      ok: errors.length === 0 && framesRendered === totalFrames && totalFrames > 0 && pxRes.nonBlackFrames === totalFrames,
      frames_rendered: framesRendered,
      expected_frames: totalFrames,
      non_black_frames: pxRes.nonBlackFrames,
      mean_lumas: pxRes.meanLumas,
      avg_ms_per_frame: avgMsPerFrame,
      checkpoints_sec: checkpoints,
      chrome_executable: chromeBin,
      errors,
    };
    fs.mkdirSync(path.dirname(smokePath), { recursive: true });
    fs.writeFileSync(smokePath, JSON.stringify(smokeReport, null, 2), "utf-8");
  }
  return {
    ok: errors.length === 0 && framesRendered === totalFrames && totalFrames > 0,
    framesRendered,
    totalFrames,
    avgMsPerFrame,
    outPath,
    errors,
  };
}

async function runExportEventsOnly(browser, projectDir, pageName, W, H, queryStr, durOpt, outJsonPath, gpuMode) {
  const { server, port } = await startStaticServer(projectDir, pageName);
  let context = null;
  try {
    const opened = await openReadyPage(browser, port, pageName, W, H, 1, queryStr, { gpuMode, watchGl: true });
    context = opened.context;
    const effDur = Number(durOpt || opened.meta.duration || 3.0);
    if (opened.glLost) {
      console.error(`[capture_html] webgl_context_lost: before events export (${opened.glLostDetail || "canvas"})`);
      return false;
    }
    const seekRes = await seekPage(opened.page, 0, 0);
    if (seekRes && seekRes.glLost) {
      console.error(`[capture_html] webgl_context_lost: during events export (${seekRes.glLostDetail || "canvas"})`);
      return false;
    }
    const doc = await readAndWritePageEvents(opened.page, outJsonPath, effDur, opened.meta, { scanIfEmpty: true });
    if (opened.errors.length > 0) {
      console.error(`[capture_html] export-events page errors: ${JSON.stringify(opened.errors)}`);
      return false;
    }
    console.log(JSON.stringify({ ok: true, out: outJsonPath, count: doc.events.length, dur: doc.dur }, null, 2));
    return true;
  } finally {
    if (context) await context.close().catch(() => {});
    server.close();
  }
}

async function runReadcheck(
  browser,
  projectDir,
  pageName,
  W,
  H,
  queryStr,
  { stepSec = 0.04, cjkCps = 4.5, latinCps = 15.0, padSec = 1.5, minSec = 1.5, durOpt = null, outJsonPath = null, gpuMode = "metal" } = {}
) {
  if (![stepSec, cjkCps, latinCps, padSec, minSec].every(Number.isFinite) || stepSec <= 0 || cjkCps <= 0 || latinCps <= 0) {
    console.error("[readcheck] invalid numeric option (step, cjk-cps, latin-cps must be > 0)");
    return { exitCode: 2, report: { status: "NOT_CHECKED", passed: false, exit_code: 2, reason: "invalid_options" } };
  }
  const { server, port } = await startStaticServer(projectDir, pageName);
  let context = null;
  try {
    const opened = await openReadyPage(browser, port, pageName, W, H, 1, queryStr, { gpuMode, watchGl: false });
    context = opened.context;
    const { page, errors, meta } = opened;
    const effDur = durOpt !== null && Number.isFinite(durOpt) && durOpt > 0 ? durOpt : null;

    const raw = await page.evaluate(
      async ({ step, overrideDur }) => {
        if (typeof window.TEXTS !== "function") return { noTexts: true };
        const dur = Number(overrideDur || window.DUR || (window.__SVS_STAGE_META && window.__SVS_STAGE_META.duration) || 0);
        if (!(dur > 0)) return { noDur: true, dur };
        const Wv = window.innerWidth;
        const Hv = window.innerHeight;
        const seen = Object.create(null);
        const partial = Object.create(null);
        const passing = Object.create(null);

        for (let stepIdx = 0; ; stepIdx++) {
          const t = stepIdx * step;
          if (t > dur + 1e-9) break;
          const clampedT = Math.min(t, dur);
          if (typeof window.seek === "function") {
            await window.seek(clampedT, clampedT);
          } else if (typeof window.render === "function") {
            await window.render(clampedT);
          } else if (window.__timelines && window.__timelines.main) {
            window.__timelines.main.seek(clampedT);
          }
          const boxes = window.TEXTS(clampedT) || [];
          const vis = new Set();
          for (const b of boxes) {
            if (!b) continue;
            const id = String(b.id);
            const text = String(b.text ?? "");
            const key = id + "\u0000" + text;
            if (b.pass) {
              if (!passing[key]) passing[key] = { id, text, t0: clampedT };
              continue;
            }
            const inFrame =
              Number.isFinite(b.x0) &&
              Number.isFinite(b.y0) &&
              Number.isFinite(b.x1) &&
              Number.isFinite(b.y1) &&
              b.x0 >= 0 &&
              b.y0 >= 0 &&
              b.x1 <= Wv &&
              b.y1 <= Hv;
            if (!inFrame) {
              if (!partial[key]) {
                partial[key] = {
                  id,
                  text,
                  t0: clampedT,
                  sample_box: [b.x0, b.y0, b.x1, b.y1],
                };
              }
              continue;
            }
            vis.add(key);
            if (!seen[key]) {
              seen[key] = { id, text, t0: clampedT, run: 0, done: false };
            }
            if (!seen[key].done) {
              seen[key].run = Math.min(clampedT + step, dur) - seen[key].t0;
            }
          }
          for (const k of Object.keys(seen)) {
            if (!vis.has(k)) seen[k].done = true;
          }
        }
        for (const k of Object.keys(partial)) {
          if (seen[k]) delete partial[k];
        }
        return {
          dur,
          width: Wv,
          height: Hv,
          seen: Object.values(seen),
          partial: Object.values(partial),
          passing: Object.values(passing),
        };
      },
      { step: stepSec, overrideDur: effDur }
    );

    const writeReport = (rep) => {
      if (outJsonPath) {
        fs.mkdirSync(path.dirname(outJsonPath), { recursive: true });
        fs.writeFileSync(outJsonPath, JSON.stringify(rep, null, 2), "utf-8");
      }
      console.log(JSON.stringify(rep, null, 2));
    };

    if (raw.noTexts || raw.noDur || (!raw.seen.length && !raw.partial.length && !raw.passing.length)) {
      const reason = raw.noTexts ? "no_window_texts" : raw.noDur ? "invalid_duration" : "no_texts_returned";
      const report = {
        status: "NOT_CHECKED",
        passed: false,
        exit_code: 2,
        reason,
        duration_sec: Number(raw.dur || effDur || meta.duration || 0),
        step_sec: stepSec,
        viewport: { width: W, height: H },
        checked_count: 0,
        failed_count: 0,
        passing_count: 0,
        items: [],
        failures: [],
        passing: [],
        errors,
      };
      console.error(`[readcheck] NOT_CHECKED (${reason}): does not count as pass.`);
      writeReport(report);
      return { exitCode: 2, report };
    }

    const isCjk = (ch) => /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}]/u.test(ch);
    const calcNeed = (text) => {
      let cjkChars = 0;
      let otherChars = 0;
      for (const ch of text) {
        if (/\s/.test(ch)) continue;
        if (isCjk(ch)) cjkChars += 1;
        else otherChars += 1;
      }
      const need = Math.max(minSec, cjkChars / cjkCps + otherChars / latinCps + padSec);
      return { cjkChars, otherChars, need };
    };

    const items = [];
    const failures = [];
    for (const s of raw.seen) {
      const { cjkChars, otherChars, need } = calcNeed(s.text);
      const ok = s.run >= need - 1e-6;
      const entry = {
        id: s.id,
        text: s.text,
        t0_sec: Number(s.t0.toFixed(3)),
        visible_sec: Number(s.run.toFixed(3)),
        required_sec: Number(need.toFixed(3)),
        cjk_chars: cjkChars,
        other_chars: otherChars,
        passed: ok,
        reason: ok ? "ok" : "too_short",
      };
      items.push(entry);
      if (!ok) failures.push(entry);
    }
    for (const p of raw.partial) {
      const { cjkChars, otherChars, need } = calcNeed(p.text);
      const entry = {
        id: p.id,
        text: p.text,
        t0_sec: Number(p.t0.toFixed(3)),
        visible_sec: 0,
        required_sec: Number(need.toFixed(3)),
        cjk_chars: cjkChars,
        other_chars: otherChars,
        sample_box: p.sample_box,
        passed: false,
        reason: "never_fully_visible",
      };
      items.push(entry);
      failures.push(entry);
    }

    const passed = failures.length === 0 && errors.length === 0;
    const exitCode = passed ? 0 : 1;
    const report = {
      status: passed ? "PASS" : "FAIL",
      passed,
      exit_code: exitCode,
      reason: passed ? null : failures.length > 0 ? "readcheck_failed" : "page_errors",
      duration_sec: Number(raw.dur.toFixed(3)),
      step_sec: stepSec,
      viewport: { width: raw.width, height: raw.height },
      checked_count: items.length,
      failed_count: failures.length,
      passing_count: raw.passing.length,
      items,
      failures,
      passing: raw.passing.map((x) => ({ id: x.id, text: x.text, t0_sec: Number(x.t0.toFixed(3)), pass: true })),
      errors,
    };
    writeReport(report);
    return { exitCode, report };
  } finally {
    if (context) await context.close().catch(() => {});
    server.close();
  }
}

async function runVerifyPureFunction(browser, projectDir, pageName, W, H, queryStr, samples = 7, tol = 12, gpuMode = "metal") {
  const { server, port } = await startStaticServer(projectDir, pageName);
  let context = null;
  try {
    const opened = await openReadyPage(browser, port, pageName, W, H, 0.5, queryStr, { gpuMode, watchGl: true });
    context = opened.context;
    const { page, meta, errors } = opened;
    if (opened.glLost) errors.push(`webgl_context_lost: (${opened.glLostDetail || "canvas"})`);
    const dur = Math.max(1.0, meta.duration);
    const ts = Array.from({ length: samples }, (_, i) => Number((((i + 0.5) / samples) * dur).toFixed(4)));
    for (const sc of meta.scenes || []) {
      if (typeof sc.start === "number") ts.push(Number(Math.min(dur - 0.01, sc.start + 0.001).toFixed(4)));
    }
    const animMode = opened.plainShim ? "allow" : "disabled";
    const checks = [];
    let failed = 0;
    const uniqTs = [...new Set(ts)];
    if (uniqTs.length > 0) {
      // Cold warmup pass so Chromium font atlas / GPU glyph cache settles before a1 vs a2/a3
      for (const warmT of uniqTs) {
        await seekPage(page, warmT, warmT);
      }
      await page.screenshot({ type: "png", animations: animMode });
    }
    for (const t of uniqTs) {
      await seekPage(page, t, t);
      const a1 = await page.screenshot({ type: "png", animations: animMode });
      await seekPage(page, t, t);
      const a2 = await page.screenshot({ type: "png", animations: animMode });
      const jumpT = Number(((t + dur * 0.5) % dur).toFixed(4));
      await seekPage(page, jumpT, jumpT);
      await page.screenshot({ type: "png", animations: animMode });
      const sRes = await seekPage(page, t, t);
      if (sRes && sRes.glLost) errors.push(`webgl_context_lost: at t=${t}s (${sRes.glLostDetail || "canvas"})`);
      const a3 = await page.screenshot({ type: "png", animations: animMode });

      const d12 = await diffPngBuffers(browser, a1, a2);
      const d13 = await diffPngBuffers(browser, a1, a3);
      const worst = d12.maxDiff >= d13.maxDiff ? d12 : d13;
      const ok = worst.maxDiff <= tol;
      if (!ok) failed += 1;
      const diagnosis =
        ok
          ? "pure_ok"
          : d12.diffCount === 0 && d13.diffCount > 0
          ? "state_leak_after_jump"
          : "nondeterministic_or_jitter";
      checks.push({ t_sec: t, ok, max_diff: worst.maxDiff, diff_pixels: worst.diffCount, box: worst.box, diagnosis });
    }
    const safeAlerts = await page.evaluate(() => [...new Set(window.__SVS_SAFE_ALERTS || [])]);
    if (errors.length > 0) failed += 1;
    const report = { ok: failed === 0, tol, samples: checks.length, checks, safe_alerts: safeAlerts, errors };
    console.log(JSON.stringify(report, null, 2));
    return report.ok;
  } finally {
    if (context) await context.close().catch(() => {});
    server.close();
  }
}

async function runStillsSheet(browser, projectDir, pageName, W, H, queryStr, mode, outDir, stepSec = 1.0, gpuMode = "metal") {
  const { server, port } = await startStaticServer(projectDir, pageName);
  let context = null;
  try {
    fs.mkdirSync(outDir, { recursive: true });
    const opened = await openReadyPage(browser, port, pageName, W, H, 0.5, queryStr, { gpuMode, watchGl: true });
    context = opened.context;
    const { page, meta, errors } = opened;
    if (opened.glLost) errors.push(`webgl_context_lost: (${opened.glLostDetail || "canvas"})`);
    const dur = Math.max(0.5, meta.duration);
    const fps = meta.fps || 30;
    const times = [];
    if (mode === "scenes" && meta.scenes.length) {
      for (const s of meta.scenes) times.push([(s.start + s.end) * 0.5, s.label || s.id]);
    } else if (mode === "boundaries" && meta.scenes.length) {
      for (const s of meta.scenes) {
        if (s.start > 0.05) {
          for (const d of [-2, -1, 0, 1, 2]) times.push([Math.max(0, Math.min(dur - 0.01, s.start + d / fps)), `${s.id} ${d >= 0 ? "+" : ""}${d}f`]);
        }
      }
    } else {
      const st = Math.max(0.25, Number(stepSec) || 1.0);
      for (let t = 0; t < dur; t += st) times.push([Number(t.toFixed(3)), `${t.toFixed(2)}s`]);
    }

    const animMode = opened.plainShim ? "allow" : "disabled";
    const items = [];
    for (const [t, label] of times) {
      const tt = Math.max(0, Math.min(dur - 0.001, t));
      const sRes = await seekPage(page, tt, tt);
      if (sRes && sRes.glLost) {
        errors.push(`webgl_context_lost: at t=${tt}s (${sRes.glLostDetail || "canvas"})`);
        break;
      }
      const fp = path.join(outDir, `still_${tt.toFixed(3).replace(".", "_")}s.png`);
      const buf = await page.screenshot({ type: "png", animations: animMode });
      fs.writeFileSync(fp, buf);
      items.push({ t: tt, label, file: fp, b64: buf.toString("base64") });
    }

    let sheetPath = null;
    if (items.length > 1) {
      const cols = Math.min(W < H ? 6 : 5, items.length);
      const tw = W < H ? 240 : 384;
      const th = Math.round((tw * H) / W);
      const sCtx = await browser.newContext({ viewport: { width: cols * (tw + 8) + 8, height: 400 } });
      const sPage = await sCtx.newPage();
      await sPage.setContent(
        `<html><body style="margin:0;background:#0a0b0f;padding:8px;display:grid;grid-template-columns:repeat(${cols},${tw}px);gap:8px;font:12px ui-monospace,Menlo,monospace;color:#cbd5e1;">` +
          items
            .map(
              (it) =>
                `<div><img src="data:image/png;base64,${it.b64}" style="width:${tw}px;height:${th}px;display:block;outline:1px solid #222;" />` +
                `<div style="padding:4px 2px;">${it.t.toFixed(2)}s · ${it.label}</div></div>`
            )
            .join("") +
          "</body></html>"
      );
      await sPage.waitForLoadState("load");
      sheetPath = path.join(outDir, `sheet_${mode}.png`);
      await sPage.screenshot({ path: sheetPath, fullPage: true });
      await sCtx.close();
    }
    console.log(JSON.stringify({ ok: errors.length === 0, count: items.length, sheet: sheetPath, errors }, null, 2));
    return errors.length === 0;
  } finally {
    if (context) await context.close().catch(() => {});
    server.close();
  }
}

async function runCompareImages(browser, csvPaths, labelsCsv, outPath) {
  const paths = String(csvPaths).split(",").map((s) => path.resolve(s.trim())).filter(Boolean);
  const labels = String(labelsCsv || "").split(",");
  const tileW = paths.length > 3 ? 420 : 640;
  const items = paths.map((p, idx) => ({
    b64: fs.readFileSync(p).toString("base64"),
    label: (labels[idx] || path.basename(p)).trim(),
  }));
  const ctx = await browser.newContext({ viewport: { width: items.length * (tileW + 12) + 12, height: 320 } });
  const page = await ctx.newPage();
  await page.setContent(
    `<html><body style="margin:0;background:#0a0b0f;padding:12px;display:flex;gap:12px;align-items:flex-start;font:14px system-ui,sans-serif;color:#e2e8f0;">` +
      items
        .map(
          (it) =>
            `<div style="width:${tileW}px;"><img src="data:image/png;base64,${it.b64}" style="width:${tileW}px;display:block;outline:1px solid #262936;" />` +
            `<div style="padding:6px 2px;">${it.label}</div></div>`
        )
        .join("") +
      "</body></html>"
  );
  await page.waitForLoadState("load");
  fs.mkdirSync(path.dirname(outPath), { recursive: true });
  await page.screenshot({ path: outPath, fullPage: true });
  await ctx.close();
  console.log(JSON.stringify({ ok: true, out: outPath, compared: paths.length }, null, 2));
  return true;
}

async function runCover4k(browser, projectDir, pageName, outDir, baseName, withGuides, checkDir, gpuMode = "metal") {
  const { server, port } = await startStaticServer(projectDir, pageName);
  fs.mkdirSync(outDir, { recursive: true });
  if (withGuides) fs.mkdirSync(checkDir, { recursive: true });
  const outputs = [];
  const allErrors = [];
  try {
    const specs = [
      { key: "16x9", W: 1920, H: 1080, suffix: "land_4k" },
      { key: "3x4", W: 1080, H: 1440, suffix: "port_4k" },
    ];
    for (const sp of specs) {
      const jobs = [{ q: `ratio=${sp.key}`, dest: path.join(outDir, `${baseName}_${sp.suffix}.png`), isGuide: false }];
      if (withGuides) {
        jobs.push({ q: `ratio=${sp.key}&guides=1`, dest: path.join(checkDir, `${baseName}_${sp.suffix}_safe_check.png`), isGuide: true });
      }
      for (const jb of jobs) {
        const opened = await openReadyPage(browser, port, pageName, sp.W, sp.H, 2, jb.q, { gpuMode, watchGl: true });
        if (opened.glLost) allErrors.push(`webgl_context_lost: (${opened.glLostDetail || "canvas"})`);
        const sRes = await seekPage(opened.page, 0, 0);
        if (sRes && sRes.glLost) allErrors.push(`webgl_context_lost: (${sRes.glLostDetail || "canvas"})`);
        const buf = await opened.page.screenshot({ type: "png", animations: "disabled" });
        fs.writeFileSync(jb.dest, buf);
        allErrors.push(...opened.errors);
        await opened.context.close();
        outputs.push({
          ratio: sp.key,
          width: sp.W * 2,
          height: sp.H * 2,
          is_guide: jb.isGuide,
          path: jb.dest,
        });
      }
    }
    const ok = allErrors.length === 0;
    console.log(JSON.stringify({ ok, outputs, errors: allErrors }, null, 2));
    return ok;
  } finally {
    server.close();
  }
}

// 全局超时熔断定时器（默认 900s）
const timeoutTimer = setTimeout(async () => {
  console.error(`[capture_html] TIMEOUT after ${timeoutSec}s — aborting browser/ffmpeg processes and exiting.`);
  await cleanupAllResources();
  process.exit(124);
}, Math.round(timeoutSec * 1000));
if (typeof timeoutTimer.unref === "function") timeoutTimer.unref();

const seedDir = compareOpt ? process.cwd() : batchJsonOpt ? path.dirname(path.resolve(String(batchJsonOpt))) : path.resolve(argv[0]);
const pw = await loadBrowserLib(seedDir);
if (!pw || !pw.chromium) {
  clearTimeout(timeoutTimer);
  console.error("[capture_html] 未安装 playwright-core/playwright。请运行 `python3 scripts/check_and_setup.py --init-browser`。");
  process.exit(3);
}

const chromeBin = findChromeExecutable();
let browser = null;
let gpuMode = "metal";
try {
  const launched = await launchChromiumWithFallback(pw, chromeBin, noGpuFlag);
  browser = launched.browser;
  gpuMode = launched.gpuMode;

  if (compareOpt) {
    const outP = path.resolve(String(opt("out", "compare.png")));
    const ok = await runCompareImages(browser, compareOpt, opt("labels", ""), outP);
    process.exitCode = ok ? 0 : 1;
  } else if (cover4kMode) {
    const pDir = path.resolve(argv[0]);
    const pageName = String(opt("page", "cover_4k.html"));
    const outDir = path.resolve(String(opt("out-dir", path.join(pDir, "out"))));
    const baseName = String(opt("name", "09_cover"));
    const withGuides = Boolean(opt("guides", false));
    const checkDir = path.resolve(String(opt("check-dir", path.join(outDir, "work_checks"))));
    const ok = await runCover4k(browser, pDir, pageName, outDir, baseName, withGuides, checkDir, gpuMode);
    process.exitCode = ok ? 0 : 1;
  } else if (readcheckMode) {
    const pDir = path.resolve(argv[0]);
    const pageName = String(opt("page", "index.html"));
    const [W, H] = String(opt("size", "1080x1920")).split("x").map(Number);
    const stepVal = Number(opt("readcheck-step", opt("step", 0.04)));
    const outRc = opt("readcheck-out", null);
    const outJsonPath = outRc
      ? path.isAbsolute(String(outRc))
        ? String(outRc)
        : path.resolve(process.cwd(), String(outRc))
      : null;
    const durRaw = opt("dur", null);
    const durVal = durRaw !== null ? Number(durRaw) : null;
    const rc = await runReadcheck(browser, pDir, pageName, W, H, String(opt("query", "")), {
      stepSec: stepVal,
      cjkCps: Number(opt("cjk-cps", 4.5)),
      latinCps: Number(opt("latin-cps", 15.0)),
      padSec: Number(opt("readcheck-pad", 1.5)),
      minSec: Number(opt("readcheck-min", 1.5)),
      durOpt: durVal,
      outJsonPath,
      gpuMode,
    });
    process.exitCode = rc.exitCode;
  } else if (verifyMode) {
    const pDir = path.resolve(argv[0]);
    const pageName = String(opt("page", "anim_starter.html"));
    const [W, H] = String(opt("size", "1920x1080")).split("x").map(Number);
    const ok = await runVerifyPureFunction(
      browser,
      pDir,
      pageName,
      W,
      H,
      String(opt("query", "")),
      Number(opt("samples", 7)),
      Number(opt("tol", 12)),
      gpuMode
    );
    process.exitCode = ok ? 0 : 1;
  } else if (stillsMode) {
    const pDir = path.resolve(argv[0]);
    const pageName = String(opt("page", "anim_starter.html"));
    const [W, H] = String(opt("size", "1920x1080")).split("x").map(Number);
    const outDir = path.resolve(String(opt("out-dir", path.join(pDir, "out", "stills"))));
    const ok = await runStillsSheet(
      browser,
      pDir,
      pageName,
      W,
      H,
      String(opt("query", "")),
      String(stillsMode),
      outDir,
      Number(opt("step", 1.0)),
      gpuMode
    );
    process.exitCode = ok ? 0 : 1;
  } else if (
    exportEventsOpt &&
    !batchJsonOpt &&
    !hasFlag("out") &&
    !hasFlag("frames") &&
    !hasFlag("from") &&
    !hasFlag("to") &&
    !hasFlag("workers") &&
    !hasFlag("film-grain") &&
    !hasFlag("alpha") &&
    !hasFlag("smoke-json") &&
    !hasFlag("smoke-checkpoints")
  ) {
    // 轻量独立导出 window.EV 模式（未指定渲染输出标志时直接导出 events JSON）
    const pDir = path.resolve(argv[0]);
    const pageName = String(opt("page", "index.html"));
    const [W, H] = String(opt("size", "1080x1920")).split("x").map(Number);
    const durRaw = opt("dur", null);
    const durVal = durRaw !== null ? Number(durRaw) : null;
    const outJsonPath = path.isAbsolute(String(exportEventsOpt))
      ? String(exportEventsOpt)
      : path.resolve(process.cwd(), String(exportEventsOpt));
    const ok = await runExportEventsOnly(browser, pDir, pageName, W, H, String(opt("query", "")), durVal, outJsonPath, gpuMode);
    process.exitCode = ok ? 0 : 1;
  } else {
    let tasks = [];
    if (batchJsonOpt) {
      const bPath = path.isAbsolute(String(batchJsonOpt)) ? String(batchJsonOpt) : path.resolve(process.cwd(), String(batchJsonOpt));
      const rawJson = JSON.parse(fs.readFileSync(bPath, "utf-8"));
      const arr = Array.isArray(rawJson) ? rawJson : rawJson.tasks || [];
      tasks = arr.map(normalizeTask);
    } else {
      tasks = [
        normalizeTask({
          projectDir: argv[0],
          page: opt("page", "index.html"),
          fps: opt("fps", 30),
          size: opt("size", "1080x1920"),
          alpha: Boolean(opt("alpha", false)),
          out: opt("out", null),
          dur: opt("dur", null),
          from: opt("from", null),
          to: opt("to", null),
          start: opt("start", 0),
          frames: opt("frames", null),
          blur: opt("blur", 1),
          shutter: opt("shutter", 0.5),
          query: opt("query", ""),
          jpeg: Boolean(opt("jpeg", false)),
          workers: opt("workers", 1),
          filmGrain: opt("film-grain", 0),
          exportEvents: exportEventsOpt,
          smokeJson: opt("smoke-json", null),
          smokeCheckpoints: Boolean(opt("smoke-checkpoints", false)),
        }),
      ];
    }

    if (!tasks.length) {
      console.error("[capture_html] Empty task list");
      process.exitCode = 2;
    } else {
      const results = [];
      const concurrency = Math.min(2, tasks.length);
      let cursor = 0;
      async function worker() {
        while (cursor < tasks.length) {
          const myIdx = cursor++;
          results[myIdx] = await captureSingleTask(browser, tasks[myIdx], chromeBin, gpuMode);
        }
      }
      await Promise.all(Array.from({ length: concurrency }, () => worker()));

      const failed = results.filter((r) => !r || !r.ok);
      if (failed.length > 0) {
        const f0 = failed[0];
        console.error(`[capture_html] FAILED: frames=${f0.framesRendered}/${f0.totalFrames}, errors=${JSON.stringify(f0.errors)}`);
        process.exitCode = 1;
      } else {
        for (const r of results) console.log(`[capture_html] OK: ${r.framesRendered} frames (${r.avgMsPerFrame} ms/f) -> ${r.outPath}`);
      }
    }
  }
} finally {
  clearTimeout(timeoutTimer);
  await cleanupAllResources();
}
