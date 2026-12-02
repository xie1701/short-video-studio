/* stage_contract.js — 统一舞台运行契约（window.DUR / READY / OPUSCAR_META / EV / TEXTS / seek / render）
 * 同时兼容本仓 capture_html_video.mjs、readcheck 阅读门禁、以及物理音频引擎 0ms 事件总线。
 * 挂载：window.OpuscarRuntime.StageContract / createStageContract
 */
(function (root, factory) {
  const api = factory(root);
  if (typeof module === "object" && module && module.exports) {
    module.exports = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : window, function (root) {
  "use strict";

  const NS = (root.OpuscarRuntime = root.OpuscarRuntime || {});

  function round4(v) {
    return Math.round((Number(v) || 0) * 10000) / 10000;
  }

  function clamp(v, lo, hi) {
    return Math.max(lo, Math.min(hi, v));
  }

  function createStageContract(options) {
    const cfg = options || {};
    const dur = Math.max(0.1, Number(cfg.dur || cfg.duration || 10));
    const width = Math.max(2, Math.round(Number(cfg.width || 1080)));
    const height = Math.max(2, Math.round(Number(cfg.height || 1920)));
    const fps = Math.max(1, Number(cfg.fps || 30));
    const compositorId = String(cfg.compositorId || "ink_wash_paper");
    const surfaceTone = String(cfg.surfaceTone || "paper");
    const cadenceFps = Math.max(1, Number(cfg.cadenceFps || 12));

    let renderCallback = typeof cfg.render === "function" ? cfg.render : typeof cfg.onRender === "function" ? cfg.onRender : null;
    let lastRenderedT = null;
    let isRendering = false;
    let eventOrderSeq = 0;

    const eventMap = new Map();
    const textEntries = [];
    const textIndexById = new Map();

    const meta = {
      compositorId: compositorId,
      surfaceTone: surfaceTone,
      cadenceFps: cadenceFps,
      width: width,
      height: height,
      fps: fps,
      dur: dur,
    };

    function syncGlobalEvents() {
      const sorted = Array.from(eventMap.values())
        .sort(function (a, b) {
          if (a.ev.t !== b.ev.t) return a.ev.t - b.ev.t;
          return a.seq - b.seq;
        })
        .map(function (item) {
          return Object.assign({}, item.ev);
        });
      root.EV = sorted;
      return sorted;
    }

    function emitEvent(t, type, payload) {
      const extra = payload && typeof payload === "object" ? payload : {};
      const evTime = round4(clamp(Number(t) || 0, 0, dur));
      const evType = String(type || "cue");
      const evMaterial = String(extra.material || compositorId);
      const evIntensity = extra.intensity === undefined ? 1.0 : clamp(Number(extra.intensity), 0, 2);
      const evPan = extra.pan === undefined ? 0.0 : clamp(Number(extra.pan), -1, 1);

      const ev = Object.assign({}, extra, {
        t: evTime,
        type: evType,
        material: evMaterial,
        intensity: evIntensity,
        pan: evPan,
      });

      if (ev.t1 !== undefined) {
        ev.t1 = round4(clamp(Number(ev.t1) || evTime, evTime, dur));
      }

      const dedupKey = [
        Math.round(evTime * 10000),
        evType,
        evMaterial,
        ev.t1 !== undefined ? Math.round(ev.t1 * 10000) : "",
        ev.cue !== undefined ? String(ev.cue) : "",
        ev.id !== undefined ? String(ev.id) : "",
      ].join("|");

      if (eventMap.has(dedupKey)) {
        const existing = eventMap.get(dedupKey);
        existing.ev = ev;
      } else {
        eventMap.set(dedupKey, { seq: eventOrderSeq++, ev: ev });
      }
      syncGlobalEvents();
      return ev;
    }

    function addSilence(t0, t1, reason) {
      const start = round4(clamp(Number(t0) || 0, 0, dur));
      const end = round4(clamp(Number(t1) || 0, start, dur));
      if (end <= start) return null;
      return emitEvent(start, "silence", {
        t1: end,
        material: compositorId,
        intensity: 0,
        pan: 0,
        reason: String(reason || "dramatic_hold"),
      });
    }

    function clearEvents() {
      eventMap.clear();
      eventOrderSeq = 0;
      root.EV = [];
    }

    function getEvents() {
      return syncGlobalEvents();
    }

    function clearTexts() {
      textEntries.length = 0;
      textIndexById.clear();
    }

    /**
     * 注册当前帧中的文本块（打字机效果须首帧即传入完整 fullText）。
     */
    function registerText(id, fullText, x0, y0, x1, y1, opts) {
      const textStr = String(fullText === undefined || fullText === null ? "" : fullText);
      if (!textStr.trim()) return null;
      const extra = opts && typeof opts === "object" ? opts : {};
      const nx0 = Number(x0) || 0;
      const ny0 = Number(y0) || 0;
      const nx1 = Number(x1) || 0;
      const ny1 = Number(y1) || 0;
      const key = String(id || "txt_" + textEntries.length);
      const entry = {
        id: key,
        text: textStr,
        x0: Math.min(nx0, nx1),
        y0: Math.min(ny0, ny1),
        x1: Math.max(nx0, nx1),
        y1: Math.max(ny0, ny1),
        pass: Boolean(extra.pass),
      };
      if (textIndexById.has(key)) {
        textEntries[textIndexById.get(key)] = entry;
      } else {
        textIndexById.set(key, textEntries.length);
        textEntries.push(entry);
      }
      return entry;
    }

    function getTextsSnapshot() {
      return textEntries.map(function (it) {
        return Object.assign({}, it);
      });
    }

    function setRenderer(fn) {
      renderCallback = typeof fn === "function" ? fn : null;
      return contract;
    }

    function seek(t, frameCenterT) {
      const clampedT = clamp(Number(t) || 0, 0, dur);
      const centerT = frameCenterT === undefined || frameCenterT === null ? clampedT : clamp(Number(frameCenterT) || 0, 0, dur);
      if (root.SVSStage && typeof root.SVSStage === "object") {
        root.SVSStage.frameT = centerT;
      }
      clearTexts();
      lastRenderedT = clampedT;
      if (renderCallback) {
        isRendering = true;
        try {
          const ret = renderCallback(clampedT, centerT, contract);
          if (ret && typeof ret.then === "function") {
            return ret.finally(function () {
              isRendering = false;
            });
          }
          isRendering = false;
          return ret;
        } catch (err) {
          isRendering = false;
          throw err;
        }
      }
      return undefined;
    }

    function textsAt(t) {
      if (t !== undefined && t !== null && !isRendering) {
        const clampedT = clamp(Number(t) || 0, 0, dur);
        if (renderCallback && (lastRenderedT === null || Math.abs(lastRenderedT - clampedT) > 1e-6)) {
          seek(clampedT, clampedT);
        }
      }
      return getTextsSnapshot();
    }

    function markReady(flag) {
      root.READY = flag === undefined ? true : Boolean(flag);
      return root.READY;
    }

    // 挂载全局契约符号
    root.DUR = dur;
    root.READY = Boolean(cfg.ready === true);
    root.OPUSCAR_META = {
      compositorId: meta.compositorId,
      surfaceTone: meta.surfaceTone,
      cadenceFps: meta.cadenceFps,
    };
    root.__SVS_STAGE_META = Object.assign({}, root.__SVS_STAGE_META || {}, {
      width: width,
      height: height,
      fps: fps,
      duration: dur,
      scenes: Array.isArray(cfg.scenes) ? cfg.scenes : [],
      cues: Array.isArray(cfg.cues) ? cfg.cues : [],
      compositorId: compositorId,
      surfaceTone: surfaceTone,
      cadenceFps: cadenceFps,
    });
    root.EV = [];
    root.TEXTS = textsAt;
    root.seek = seek;
    root.render = seek;

    const contract = {
      dur: dur,
      width: width,
      height: height,
      fps: fps,
      meta: meta,
      emitEvent: emitEvent,
      addSilence: addSilence,
      clearEvents: clearEvents,
      getEvents: getEvents,
      clearTexts: clearTexts,
      registerText: registerText,
      getTexts: getTextsSnapshot,
      setRenderer: setRenderer,
      seek: seek,
      render: seek,
      markReady: markReady,
    };

    return contract;
  }

  const StageContract = {
    createStageContract: createStageContract,
  };

  NS.StageContract = StageContract;
  NS.createStageContract = createStageContract;

  return StageContract;
});
