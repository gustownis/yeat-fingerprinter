const SESSION_KEY_STORAGE = "yeat_fp_api_key";
const ACK_STORAGE = "yeat_fp_ack_v1";
const SVG_NS = "http://www.w3.org/2000/svg";
const MAX_INLINE_MATCH_TABS = 4;
const MIC_PROBE_SCHEDULE_SEC = [4.0, 7.5, 11.0];
const MIC_MAX_SECONDS = 15.0;
const MIC_MIN_MANUAL_STOP_SEC = 1.5;
const MIC_QUIET_THRESHOLD = 0.004;
const ALLOWED_EMBED_HOSTS = new Set([
  "youtube-nocookie.com",
  "www.youtube-nocookie.com",
  "www.youtube.com",
  "w.soundcloud.com",
  "www.tiktok.com",
  "www.instagram.com",
  "streamable.com",
]);
const MIC_WORKLET_CODE = `
class YeatMicCaptureProcessor extends AudioWorkletProcessor {
  process(inputs) {
    const ch = inputs?.[0]?.[0];
    if (ch && ch.length) {
      this.port.postMessage(new Float32Array(ch));
    }
    return true;
  }
}
registerProcessor("yeat-mic-capture", YeatMicCaptureProcessor);
`;

const state = {
  apiKey: sessionStorage.getItem(SESSION_KEY_STORAGE) || "",
  authRequired: false,
  indexedClips: 0,
  lastFile: null,
  lastUrl: "",
  lastMode: null, // "file" | "url"
  lastScanOpts: null, // { timeline, speed, pitch }
  timestampSource: null, // file or URL the current "Start at" value was last used on
  identifyAbort: null,
  localAudioUrl: null,
  embedVisible: true,
  lastEmbedInfo: null,
  embedReqId: 0,
  previewBlobUrl: null,
  activePreviewTrackId: null,
  activePreviewAudio: null,
  activeMatchResponse: null,
  selectedCandidateIdx: 0,
  activeTimelineResponse: null,
  selectedSegmentIdx: 0,
  searchTabFilter: "all",
  searchDbStatusFilter: "all",
  searchTimer: null,
  searchSeq: 0,
  searchSelectedMeta: null,
  dbFile: null,
  dbImporting: false,
  syncPollTimer: null,
  syncRunning: false,
  refreshSyncPending: false,
  trackerRefreshing: false,
  appUpdating: false,
  addTabFilter: "all",
  addSearchTimer: null,
  addSearchSeq: 0,
  addSelectedEntry: null,
  addAudioFile: null,
  addIndexing: false,
  ackModalOpen: false,
  ackInfoMode: false,
  clipSeq: 0,
  detailSeq: 0,
  history: [],
  activeHistoryIdx: -1,
  copyTimers: new WeakMap(),
  dragDepth: 0,
  toastTimer: null,
  mic: {
    starting: false,
    active: false,
    finalizing: false,
    sessionId: 0,
    stream: null,
    ctx: null,
    source: null,
    analyser: null,
    captureNode: null,
    zeroGain: null,
    chunks: [],
    totalSamples: 0,
    sampleRate: 48000,
    startedAt: 0,
    tickTimer: 0,
    probeIdx: 0,
    probeInFlight: false,
    probeAbort: null,
    peakRms: 0,
    deviceId: "",
  },
};

const els = {
  appWrap: document.querySelector(".app-wrap"),
  srStatus: document.getElementById("sr-status"),
  healthPill: document.getElementById("health-pill"),
  healthDot: document.getElementById("health-dot"),
  healthText: document.getElementById("health-text"),
  syncMeta: document.getElementById("sync-meta"),
  appUpdateBtn: document.getElementById("app-update-btn"),
  refreshTrackerBtn: document.getElementById("refresh-tracker-btn"),
  footStats: document.getElementById("foot-stats"),
  apiKeyBtn: document.getElementById("api-key-btn"),
  authBanner: document.getElementById("auth-banner"),
  apiKeyForm: document.getElementById("api-key-form"),
  apiKeyInput: document.getElementById("api-key-input"),
  apiKeyClear: document.getElementById("api-key-clear"),
  authHint: document.getElementById("auth-hint"),
  tabIdentify: document.getElementById("tab-identify"),
  tabSearch: document.getElementById("tab-search"),
  tabDatabase: document.getElementById("tab-database"),
  viewIdentify: document.getElementById("view-identify"),
  viewSearch: document.getElementById("view-search"),
  viewDatabase: document.getElementById("view-database"),
  emptyDbBanner: document.getElementById("empty-db-banner"),
  emptyDbOpenBtn: document.getElementById("empty-db-open-btn"),
  dragOverlay: document.getElementById("drag-overlay"),
  dropzone: document.getElementById("dropzone"),
  pasteKbd: document.getElementById("paste-kbd"),
  fileInput: document.getElementById("file-input"),
  micCard: document.getElementById("mic-card"),
  micBtn: document.getElementById("mic-btn"),
  micTitle: document.getElementById("mic-title"),
  micSub: document.getElementById("mic-sub"),
  micLiveControls: document.getElementById("mic-live-controls"),
  micMeterFill: document.getElementById("mic-meter-fill"),
  micTimer: document.getElementById("mic-timer"),
  micCancel: document.getElementById("mic-cancel"),
  micHint: document.getElementById("mic-hint"),
  micDeviceSelect: document.getElementById("mic-device-select"),
  urlForm: document.getElementById("url-form"),
  urlInput: document.getElementById("url-input"),
  urlSubmit: document.getElementById("url-submit"),
  urlHint: document.getElementById("url-hint"),
  optTimeline: document.getElementById("opt-timeline"),
  optSpeed: document.getElementById("opt-speed"),
  optPitch: document.getElementById("opt-pitch"),
  optTimestamp: document.getElementById("opt-timestamp"),
  rescanBtn: document.getElementById("rescan-btn"),
  clipBar: document.getElementById("clip-bar"),
  clipName: document.getElementById("clip-name"),
  clipMeta: document.getElementById("clip-meta"),
  clipScanHere: document.getElementById("clip-scan-here"),
  clipEmbedToggle: document.getElementById("clip-embed-toggle"),
  clipOpenLink: document.getElementById("clip-open-link"),
  clipClear: document.getElementById("clip-clear"),
  localAudio: document.getElementById("local-audio"),
  localVideo: document.getElementById("local-video"),
  clipEmbed: document.getElementById("clip-embed"),
  scanProgress: document.getElementById("scan-progress"),
  scanStatus: document.getElementById("scan-status"),
  scanCancel: document.getElementById("scan-cancel"),
  identifyError: document.getElementById("identify-error"),
  resultArea: document.getElementById("result-area"),
  historyWrap: document.getElementById("history-wrap"),
  historyCount: document.getElementById("history-count"),
  historyClear: document.getElementById("history-clear"),
  historyList: document.getElementById("history-list"),
  searchInput: document.getElementById("search-input"),
  searchStatus: document.getElementById("search-status"),
  searchResults: document.getElementById("search-results"),
  searchDetail: document.getElementById("search-detail"),
  dbStatusSummary: document.getElementById("db-status-summary"),
  dbDropzone: document.getElementById("db-dropzone"),
  dbFileInput: document.getElementById("db-file-input"),
  dbFileLabel: document.getElementById("db-file-label"),
  dbFileSub: document.getElementById("db-file-sub"),
  dbImportForm: document.getElementById("db-import-form"),
  dbUrlInput: document.getElementById("db-url-input"),
  dbImportBtn: document.getElementById("db-import-btn"),
  dbReplaceConfirmWrap: document.getElementById("db-replace-confirm-wrap"),
  dbReplaceConfirm: document.getElementById("db-replace-confirm"),
  dbImportProgress: document.getElementById("db-import-progress"),
  dbImportStatus: document.getElementById("db-import-status"),
  dbImportNotice: document.getElementById("db-import-notice"),
  syncAutoToggle: document.getElementById("sync-auto-toggle"),
  syncRetryFailed: document.getElementById("sync-retry-failed"),
  syncStartBtn: document.getElementById("sync-start-btn"),
  syncCancelBtn: document.getElementById("sync-cancel-btn"),
  syncProgress: document.getElementById("sync-progress"),
  syncStatusText: document.getElementById("sync-status-text"),
  syncNotice: document.getElementById("sync-notice"),
  addTrackerSearch: document.getElementById("add-tracker-search"),
  addTrackerStatus: document.getElementById("add-tracker-status"),
  addTrackerResults: document.getElementById("add-tracker-results"),
  addSelectedEntry: document.getElementById("add-selected-entry"),
  addAudioDrop: document.getElementById("add-audio-drop"),
  addAudioInput: document.getElementById("add-audio-input"),
  addAudioLabel: document.getElementById("add-audio-label"),
  addAudioSub: document.getElementById("add-audio-sub"),
  addTrackSubmit: document.getElementById("add-track-submit"),
  addTrackProgress: document.getElementById("add-track-progress"),
  addTrackStatus: document.getElementById("add-track-status"),
  addTrackNotice: document.getElementById("add-track-notice"),
  creditsBtn: document.getElementById("credits-btn"),
  ackModal: document.getElementById("ack-modal"),
  ackTitle: document.getElementById("ack-title"),
  ackCheckWrap: document.getElementById("ack-check-wrap"),
  ackCheckbox: document.getElementById("ack-checkbox"),
  ackContinue: document.getElementById("ack-continue"),
  ackClose: document.getElementById("ack-close"),
  toast: document.getElementById("toast"),
};

function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "className") node.className = v;
    else if (k === "textContent") node.textContent = v;
    else if (k === "dataset" && typeof v === "object") {
      for (const [dk, dv] of Object.entries(v)) {
        if (dv !== undefined && dv !== null) node.dataset[dk] = String(dv);
      }
    } else if (k.startsWith("on") && typeof v === "function") {
      node.addEventListener(k.slice(2).toLowerCase(), v);
    } else if (v === true) {
      node.setAttribute(k, "");
    } else {
      node.setAttribute(k, String(v));
    }
  }
  for (const child of Array.isArray(children) ? children : [children]) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

function svgIcon(paths, viewBox = "0 0 24 24", opts = {}) {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("viewBox", viewBox);
  svg.setAttribute("aria-hidden", "true");
  if (opts.className) svg.setAttribute("class", opts.className);
  if (opts.fill) {
    svg.setAttribute("fill", opts.fill);
  } else {
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", opts.strokeWidth || "2");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
  }
  for (const def of paths) {
    const child = document.createElementNS(SVG_NS, def.tag || "path");
    for (const [ak, av] of Object.entries(def)) {
      if (ak !== "tag") child.setAttribute(ak, av);
    }
    svg.appendChild(child);
  }
  return svg;
}

const ICONS = {
  download: () =>
    svgIcon([
      { d: "M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" },
      { tag: "polyline", points: "7 10 12 15 17 10" },
      { tag: "line", x1: "12", y1: "15", x2: "12", y2: "3" },
    ]),
  check: () => svgIcon([{ tag: "polyline", points: "20 6 9 17 4 12" }]),
  external: () =>
    svgIcon([
      { d: "M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6" },
      { tag: "polyline", points: "15 3 21 3 21 9" },
      { tag: "line", x1: "10", y1: "14", x2: "21", y2: "3" },
    ]),
  copy: () =>
    svgIcon([
      { tag: "rect", x: "9", y: "9", width: "13", height: "13", rx: "2", ry: "2" },
      { d: "M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" },
    ]),
  play: () =>
    svgIcon([{ d: "M5 3l14 9-14 9V3z" }], "0 0 24 24", {
      fill: "currentColor",
      className: "icon-play",
    }),
  pause: () =>
    svgIcon(
      [
        { tag: "rect", x: "6", y: "4", width: "4", height: "16", rx: "1" },
        { tag: "rect", x: "14", y: "4", width: "4", height: "16", rx: "1" },
      ],
      "0 0 24 24",
      { fill: "currentColor" }
    ),
  volume: () =>
    svgIcon([
      { tag: "polygon", points: "11 5 6 9 2 9 2 15 6 15 11 19 11 5" },
      { d: "M15.54 8.46a5 5 0 0 1 0 7.07" },
    ]),
  muted: () =>
    svgIcon([
      { tag: "polygon", points: "11 5 6 9 2 9 2 15 6 15 11 19 11 5" },
      { tag: "line", x1: "23", y1: "9", x2: "17", y2: "15" },
      { tag: "line", x1: "17", y1: "9", x2: "23", y2: "15" },
    ]),
};

function announce(msg) {
  if (!els.srStatus) return;
  els.srStatus.textContent = "";
  requestAnimationFrame(() => {
    els.srStatus.textContent = msg;
  });
}

function safeHttpUrl(raw) {
  if (!raw || typeof raw !== "string") return "";
  try {
    const u = new URL(raw.trim());
    if (u.protocol === "https:" || u.protocol === "http:") return u.href;
  } catch {
    return "";
  }
  return "";
}

function extractPastedUrl(raw) {
  let s = String(raw ?? "").trim();
  if (!s) return "";
  const md = /^\[[^\]]*\]\((https?:\/\/[^)\s]+)\)$/i.exec(s);
  if (md) s = md[1].trim();
  if (
    s.length >= 2 &&
    ((s[0] === "<" && s[s.length - 1] === ">") ||
      (s[0] === '"' && s[s.length - 1] === '"') ||
      (s[0] === "'" && s[s.length - 1] === "'") ||
      (s[0] === "`" && s[s.length - 1] === "`"))
  ) {
    s = s.slice(1, -1).trim();
  }
  if (!/^https?:\/\/\S+$/i.test(s)) return "";
  return safeHttpUrl(s);
}

function getDbState(item) {
  if (item && typeof item.db_state === "string" && item.db_state) return item.db_state;
  return item && item.in_db === false ? "not_in_db" : "in_db";
}

function makeDbStatusChip(item) {
  const dbState = getDbState(item);
  if (dbState === "in_db") {
    return el("span", { className: "status-chip in-db", textContent: "In DB" });
  }
  if (dbState === "linked_in_db") {
    return el("span", {
      className: "status-chip linked",
      textContent: "In DB · Released",
      title: "Audio is indexed via the linked Released track",
    });
  }
  if (dbState === "unavailable") {
    const isRelLost =
      (item.sheet_tab || "").toLowerCase() === "released" &&
      String(item.quality || "").trim().toLowerCase() === "lost";
    return el("span", {
      className: "status-chip unavailable",
      textContent: isRelLost ? "Lost" : "Unavailable",
      title: isRelLost
        ? "Marked Lost on the tracker with no leaked audio"
        : "Marked Confirmed, Rumored, or Not Available on the tracker",
    });
  }
  return el("span", { className: "status-chip missing", textContent: "Not in DB" });
}

function fmtMmss(sec) {
  const s = Math.max(0, Math.round(Number(sec) || 0));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

// Identify stops after 1:30 and Timeline after 10:00, so say so when the clip went on.
function scanLimitNote(res, scannedSec) {
  if (!res.truncated) return null;
  const start = Number(res.start_sec) || 0;
  const full = Number(res.source_duration_sec) || 0;
  const scanned =
    start >= 1
      ? `Scanned ${fmtMmss(start)} – ${fmtMmss(start + scannedSec)}`
      : `Scanned first ${fmtMmss(scannedSec)}`;
  return el("p", {
    className: "muted scan-limit-note",
    textContent: full > 0 ? `${scanned} of ${fmtMmss(full)}` : `${scanned} only`,
  });
}

function fmtBytes(bytes) {
  const n = Number(bytes) || 0;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

function fmtPct(pct) {
  const n = Number(pct) || 0;
  return n >= 99.95 ? "100%" : `${n.toFixed(1)}%`;
}

function hasDistinctRecordingEra(track) {
  if (!track || (track.sheet_tab || "").toLowerCase() !== "released") return false;
  const rec = String(track.recording_era ?? track.parsed?.recording_era ?? "").trim();
  const rel = String(track.era ?? "").trim();
  if (!rec || ["n/a", "unknown", "?"].includes(rec.toLowerCase())) return false;
  if (!rel) return false;
  return rec.toLowerCase() !== rel.toLowerCase();
}

function formatCompactEra(track) {
  if (hasDistinctRecordingEra(track)) {
    const rec = String(track.recording_era ?? track.parsed?.recording_era ?? "").trim();
    return `${rec} → ${track.era}`;
  }
  return track?.era || "Unknown era";
}

function eraInitials(era) {
  const words = String(era || "Y")
    .replace(/[^a-zA-Z0-9\s]/g, " ")
    .trim()
    .split(/\s+/)
    .filter(Boolean);
  if (!words.length) return "Y";
  if (words.length === 1) return words[0].slice(0, 2).toUpperCase();
  return (words[0][0] + words[1][0]).toUpperCase();
}

function showToast(msg, kind = "") {
  clearTimeout(state.toastTimer);
  els.toast.textContent = msg;
  els.toast.className = `toast${kind ? ` ${kind}` : ""}`;
  els.toast.hidden = false;
  state.toastTimer = setTimeout(() => {
    els.toast.hidden = true;
  }, 3200);
}

function apiHeaders(extra = {}) {
  const h = { ...extra };
  if (state.apiKey) h["X-API-Key"] = state.apiKey;
  return h;
}

async function copyText(text, btn, originalLabel, withIcon = false) {
  try {
    await navigator.clipboard.writeText(text);
    showToast("Copied to clipboard", "ok");
    if (btn) {
      const prevTimer = state.copyTimers.get(btn);
      if (prevTimer) clearTimeout(prevTimer);
      btn.classList.add("copied");
      if (withIcon) {
        btn.replaceChildren(ICONS.check(), el("span", { textContent: "Copied" }));
      } else {
        btn.textContent = "Copied";
      }
      const timer = setTimeout(() => {
        btn.classList.remove("copied");
        if (withIcon) {
          btn.replaceChildren(ICONS.copy(), el("span", { textContent: originalLabel }));
        } else {
          btn.textContent = originalLabel;
        }
        state.copyTimers.delete(btn);
      }, 1600);
      state.copyTimers.set(btn, timer);
    }
  } catch {
    showToast("Could not copy to clipboard", "err");
  }
}

function getActiveNativeMedia() {
  if (!els.localVideo.hidden && els.localVideo.getAttribute("src")) return els.localVideo;
  if (!els.localAudio.hidden && els.localAudio.getAttribute("src")) return els.localAudio;
  return null;
}

function revokeLocalAudio() {
  state.embedReqId += 1;
  if (state.localAudioUrl) {
    URL.revokeObjectURL(state.localAudioUrl);
    state.localAudioUrl = null;
  }
  els.localAudio.pause();
  els.localAudio.removeAttribute("src");
  els.localAudio.hidden = true;
  els.localVideo.pause();
  els.localVideo.removeAttribute("src");
  els.localVideo.hidden = true;
  els.clipEmbed.replaceChildren();
  els.clipEmbed.className = "clip-embed";
  els.clipEmbed.hidden = true;
  els.clipEmbedToggle.hidden = true;
  els.clipEmbedToggle.textContent = "Hide preview";
  els.clipOpenLink.hidden = true;
  els.clipOpenLink.removeAttribute("href");
  state.lastEmbedInfo = null;
  state.embedVisible = true;
  els.clipScanHere.hidden = true;
  els.clipScanHere.textContent = "Identify from 0:00";
}

function isAllowedEmbedUrl(rawUrl) {
  try {
    const u = new URL(rawUrl);
    return u.protocol === "https:" && ALLOWED_EMBED_HOSTS.has(u.hostname.toLowerCase());
  } catch {
    return false;
  }
}

function isNumericIpHost(hostname) {
  const h = String(hostname || "").trim();
  if (!h) return false;
  return /^\d{1,3}(\.\d{1,3}){3}$/.test(h) || h.includes(":");
}

function extractYoutubeEmbedId(embedUrl) {
  try {
    const u = new URL(embedUrl);
    const host = u.hostname.toLowerCase();
    if (!["www.youtube-nocookie.com", "youtube-nocookie.com", "www.youtube.com", "youtube.com"].includes(host)) {
      return "";
    }
    const m = /^\/embed\/([A-Za-z0-9_-]{11})(?:\/|$)/.exec(u.pathname || "");
    return m ? m[1] : "";
  } catch {
    return "";
  }
}

function quickClientEmbedHint(rawUrl, startSec = 0) {
  let u;
  try {
    u = new URL(String(rawUrl || "").trim());
  } catch {
    return null;
  }
  if (u.protocol !== "http:" && u.protocol !== "https:") return null;
  const host = u.hostname.toLowerCase().replace(/^www\./, "");
  const path = u.pathname || "";
  const parts = path.split("/").filter(Boolean);

  if (host === "youtu.be" && parts[0] && /^[A-Za-z0-9_-]{11}$/.test(parts[0])) {
    const qs = startSec >= 1 ? `&start=${Math.floor(startSec)}` : "";
    return {
      embeddable: true,
      provider: "YouTube",
      kind: "iframe",
      embed_url: `https://www.youtube-nocookie.com/embed/${parts[0]}?rel=0${qs}`,
      canonical_url: u.href,
      title: "",
      author: "",
      aspect: "16:9",
      needs_auth_stream: false,
    };
  }
  if (["youtube.com", "m.youtube.com", "music.youtube.com"].includes(host)) {
    let vid = "";
    let isShort = false;
    if (path === "/watch") vid = u.searchParams.get("v") || "";
    else if (parts.length >= 2 && ["shorts", "embed", "live", "v"].includes(parts[0])) {
      vid = parts[1];
      isShort = parts[0] === "shorts";
    }
    if (/^[A-Za-z0-9_-]{11}$/.test(vid)) {
      const qs = startSec >= 1 ? `&start=${Math.floor(startSec)}` : "";
      return {
        embeddable: true,
        provider: isShort ? "YouTube Shorts" : "YouTube",
        kind: "iframe",
        embed_url: `https://www.youtube-nocookie.com/embed/${vid}?rel=0${qs}`,
        canonical_url: u.href,
        title: "",
        author: "",
        aspect: isShort ? "9:16" : "16:9",
        needs_auth_stream: false,
      };
    }
  }
  if (host.endsWith("tiktok.com")) {
    const m = /\/video\/(\d{8,25})/.exec(path);
    if (m) {
      return {
        embeddable: true,
        provider: "TikTok",
        kind: "iframe",
        embed_url: `https://www.tiktok.com/player/v1/${m[1]}?music_info=1&description=0&autoplay=0`,
        canonical_url: u.href,
        title: "",
        author: "",
        aspect: "9:16",
        needs_auth_stream: false,
      };
    }
  }
  if (host === "instagram.com") {
    const m = /^\/(reel|reels|p|tv)\/([A-Za-z0-9_-]+)/i.exec(path);
    if (m) {
      const seg = m[1].toLowerCase() === "reels" ? "reel" : m[1].toLowerCase();
      return {
        embeddable: true,
        provider: "Instagram",
        kind: "iframe",
        embed_url: `https://www.instagram.com/${seg}/${m[2]}/embed/`,
        canonical_url: u.href,
        title: "",
        author: "",
        aspect: "9:16",
        needs_auth_stream: false,
      };
    }
  }
  if (host === "streamable.com") {
    const m = /^\/(?:e\/|o\/)?([A-Za-z0-9]{4,16})(?:\/|$)/.exec(path);
    if (m) {
      return {
        embeddable: true,
        provider: "Streamable",
        kind: "iframe",
        embed_url: `https://streamable.com/e/${m[1]}`,
        canonical_url: u.href,
        title: "",
        author: "",
        aspect: "16:9",
        needs_auth_stream: false,
      };
    }
  }
  const lowPath = path.toLowerCase();
  const isAudioExt = [".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".opus"].some((e) => lowPath.endsWith(e));
  const isVideoExt = [".mp4", ".webm", ".mov", ".m4v"].some((e) => lowPath.endsWith(e));
  if (isAudioExt || isVideoExt) {
    const prov =
      host === "cdn.discordapp.com" || host === "media.discordapp.net"
        ? "Discord"
        : host.endsWith("catbox.moe")
          ? "Catbox"
          : host;
    return {
      embeddable: true,
      provider: prov,
      kind: isAudioExt ? "audio" : "video",
      embed_url: u.href,
      canonical_url: u.href,
      title: decodeURIComponent(parts[parts.length - 1] || ""),
      author: "",
      aspect: isAudioExt ? "audio" : "16:9",
      needs_auth_stream: false,
    };
  }
  return null;
}

function applyEmbedVisibility() {
  const info = state.lastEmbedInfo;
  if (!info || !info.embeddable) {
    els.clipEmbed.hidden = true;
    els.localAudio.hidden = true;
    els.localVideo.hidden = true;
    els.clipEmbedToggle.hidden = true;
    updateScanHereButton();
    return;
  }
  els.clipEmbedToggle.hidden = false;
  els.clipEmbedToggle.textContent = state.embedVisible ? "Hide preview" : "Show preview";
  if (info.kind === "iframe") {
    els.clipEmbed.hidden = !state.embedVisible;
    els.localAudio.hidden = true;
    els.localVideo.hidden = true;
  } else if (info.kind === "audio") {
    els.clipEmbed.hidden = true;
    els.localVideo.hidden = true;
    els.localAudio.hidden = !state.embedVisible;
  } else if (info.kind === "video") {
    els.clipEmbed.hidden = true;
    els.localAudio.hidden = true;
    els.localVideo.hidden = !state.embedVisible;
  }
  updateScanHereButton();
}

function updateClipHeaderFromEmbed(info, opts = null) {
  const scanOpts = opts || state.lastScanOpts;
  const fromSuffix = scanOpts && scanOpts.startSec > 0 ? ` · from ${fmtMmss(scanOpts.startSec)}` : "";
  const scanMode = scanOpts?.timeline ? "Timeline scan" : "Single clip identify";
  const label = info.title || info.canonical_url || state.lastUrl || "";
  if (label) els.clipName.textContent = label;
  const metaParts = [info.provider || "Link"];
  if (info.author) metaParts.push(info.author);
  metaParts.push(`${scanMode}${fromSuffix}`);
  els.clipMeta.textContent = metaParts.join(" · ");
  const openHref = safeHttpUrl(info.canonical_url || state.lastUrl);
  if (openHref) {
    els.clipOpenLink.href = openHref;
    els.clipOpenLink.hidden = false;
  } else {
    els.clipOpenLink.hidden = true;
    els.clipOpenLink.removeAttribute("href");
  }
}

async function renderUrlEmbed(info, opts = null, { preserveIframeIfSame = false } = {}) {
  const reqId = state.embedReqId;
  state.lastEmbedInfo = info;
  updateClipHeaderFromEmbed(info, opts);
  els.clipBar.hidden = false;

  if (!info || !info.embeddable) {
    els.clipEmbed.replaceChildren();
    els.clipEmbed.hidden = true;
    els.clipEmbedToggle.hidden = true;
    updateScanHereButton();
    return;
  }

  state.embedVisible = true;
  if (info.kind === "iframe") {
    if (!isAllowedEmbedUrl(info.embed_url)) {
      state.lastEmbedInfo = { ...info, embeddable: false, kind: "none", embed_url: "" };
      applyEmbedVisibility();
      return;
    }
    const ratioCls =
      info.aspect === "audio"
        ? "ratio-audio"
        : info.aspect === "9:16"
          ? "ratio-tall"
          : "ratio-wide";
    els.clipEmbed.className = `clip-embed ${ratioCls}`;
    const ytVid = extractYoutubeEmbedId(info.embed_url);
    const host = window.location.hostname || "";
    if (ytVid && isNumericIpHost(host)) {
      const existingFb = els.clipEmbed.querySelector(`[data-yt-fallback="${ytVid}"]`);
      if (!preserveIframeIfSame || !existingFb) {
        const isLoopback = host === "127.0.0.1" || host === "::1" || host === "[::1]";
        const watchHref = safeHttpUrl(info.canonical_url || state.lastUrl) || `https://youtu.be/${ytVid}`;
        const actions = [
          el("a", {
            className: "btn solid small",
            href: watchHref,
            target: "_blank",
            rel: "noopener noreferrer",
            textContent: "Watch on YouTube",
          }),
        ];
        if (isLoopback) {
          actions.push(
            el("button", {
              className: "chip",
              type: "button",
              textContent: "Open on localhost for inline player",
              onClick: () => {
                const u = new URL(window.location.href);
                u.hostname = "localhost";
                window.location.assign(u.href);
              },
            })
          );
        }
        const fallback = el("div", { className: "yt-ip-fallback", dataset: { ytFallback: ytVid } }, [
          el("img", {
            className: "yt-ip-fallback-img",
            src: `https://i.ytimg.com/vi/${ytVid}/hqdefault.jpg`,
            alt: "",
          }),
          el("div", { className: "yt-ip-fallback-overlay" }, [
            el("div", { className: "yt-ip-fallback-actions" }, actions),
            el("p", {
              className: "yt-ip-fallback-note",
              textContent: `YouTube blocks inline embeds on raw IP addresses (${host}). ${
                isLoopback
                  ? "Switch to localhost for the inline player."
                  : "Use localhost or your PC's .local hostname for inline playback."
              }`,
            }),
          ]),
        ]);
        els.clipEmbed.replaceChildren(fallback);
      }
    } else {
      const existing = els.clipEmbed.querySelector("iframe");
      if (!preserveIframeIfSame || !existing || existing.getAttribute("src") !== info.embed_url) {
        const iframe = el("iframe", {
          src: info.embed_url,
          title: info.title || `${info.provider || "Media"} preview`,
          loading: "eager",
          referrerpolicy: "strict-origin-when-cross-origin",
          allow: "autoplay; encrypted-media; picture-in-picture; fullscreen",
          allowfullscreen: "",
          sandbox: "allow-scripts allow-same-origin allow-presentation allow-popups allow-popups-to-escape-sandbox",
        });
        els.clipEmbed.replaceChildren(iframe);
      }
    }
    els.localAudio.pause();
    els.localAudio.removeAttribute("src");
    els.localVideo.pause();
    els.localVideo.removeAttribute("src");
    applyEmbedVisibility();
    return;
  }

  if (info.kind === "audio") {
    els.clipEmbed.replaceChildren();
    els.localVideo.pause();
    els.localVideo.removeAttribute("src");
    if (info.needs_auth_stream && state.authRequired && state.apiKey) {
      try {
        const res = await fetch(info.embed_url, { headers: apiHeaders() });
        if (state.embedReqId !== reqId) return;
        if (!res.ok) throw new Error(`Preview HTTP ${res.status}`);
        const blob = await res.blob();
        if (state.embedReqId !== reqId) return;
        if (state.localAudioUrl) URL.revokeObjectURL(state.localAudioUrl);
        state.localAudioUrl = URL.createObjectURL(blob);
        els.localAudio.src = state.localAudioUrl;
      } catch {
        els.localAudio.removeAttribute("src");
        state.lastEmbedInfo = { ...info, embeddable: false, kind: "none" };
      }
    } else if (!preserveIframeIfSame || els.localAudio.getAttribute("src") !== info.embed_url) {
      els.localAudio.src = info.embed_url;
    }
    applyEmbedVisibility();
    return;
  }

  if (info.kind === "video") {
    els.clipEmbed.replaceChildren();
    els.localAudio.pause();
    els.localAudio.removeAttribute("src");
    if (!preserveIframeIfSame || els.localVideo.getAttribute("src") !== info.embed_url) {
      els.localVideo.src = info.embed_url;
    }
    applyEmbedVisibility();
  }
}

async function loadUrlEmbed(rawUrl, startSec, opts) {
  const reqId = state.embedReqId;
  const quick = quickClientEmbedHint(rawUrl, startSec);
  const openHref = safeHttpUrl(rawUrl);
  if (openHref) {
    els.clipOpenLink.href = openHref;
    els.clipOpenLink.hidden = false;
  }
  if (quick) {
    await renderUrlEmbed(quick, opts, { preserveIframeIfSame: false });
  }
  try {
    const params = new URLSearchParams({
      url: rawUrl,
      start_sec: String(Math.max(0, Number(startSec) || 0)),
    });
    const res = await fetch(`./api/url-embed?${params.toString()}`, { headers: apiHeaders() });
    if (state.embedReqId !== reqId) return;
    if (!res.ok) return;
    const info = await res.json();
    if (state.embedReqId !== reqId) return;
    await renderUrlEmbed(info, opts, { preserveIframeIfSame: true });
  } catch {
    /* keep instant client hint or link bar */
  }
}

function revokePreviewBlob() {
  if (state.activePreviewAudio) {
    state.activePreviewAudio.pause();
    state.activePreviewAudio.removeAttribute("src");
    state.activePreviewAudio = null;
  }
  if (state.previewBlobUrl) {
    URL.revokeObjectURL(state.previewBlobUrl);
    state.previewBlobUrl = null;
  }
  state.activePreviewTrackId = null;
}

function makeCoverElement(coverUrl, era, imgClass, monoClass, altText = "", eager = false) {
  const safeUrl = safeHttpUrl(coverUrl);
  const makeMono = () => el("div", { className: monoClass, textContent: eraInitials(era) });
  if (!safeUrl) return makeMono();
  const img = el("img", {
    className: imgClass,
    src: safeUrl,
    alt: altText || (era ? `${era} cover` : ""),
    loading: eager ? "eager" : "lazy",
    decoding: "async",
    referrerpolicy: "no-referrer",
  });
  img.addEventListener("error", () => {
    if (eager) img.remove();
    else img.replaceWith(makeMono());
  });
  return img;
}

function handleTablistArrowKeys(e, container, selector, onActivate) {
  const tabs = Array.from(container.querySelectorAll(selector));
  if (tabs.length < 2) return;
  const curIdx = tabs.indexOf(document.activeElement);
  if (curIdx === -1) return;
  let nextIdx = -1;
  if (e.key === "ArrowRight") nextIdx = (curIdx + 1) % tabs.length;
  else if (e.key === "ArrowLeft") nextIdx = (curIdx - 1 + tabs.length) % tabs.length;
  else if (e.key === "Home") nextIdx = 0;
  else if (e.key === "End") nextIdx = tabs.length - 1;
  if (nextIdx === -1) return;
  e.preventDefault();
  onActivate(nextIdx, tabs[nextIdx]);
}

function switchTab(tab, { focus = false } = {}) {
  if (tab !== "identify" && (state.mic.starting || state.mic.active || state.mic.finalizing)) {
    stopMicListening({ cancel: true, silent: true });
  }
  const isId = tab === "identify";
  const isSearch = tab === "search";
  const isDb = tab === "database";

  els.tabIdentify.classList.toggle("on", isId);
  els.tabIdentify.setAttribute("aria-selected", String(isId));
  els.tabIdentify.setAttribute("tabindex", isId ? "0" : "-1");
  els.viewIdentify.hidden = !isId;

  els.tabSearch.classList.toggle("on", isSearch);
  els.tabSearch.setAttribute("aria-selected", String(isSearch));
  els.tabSearch.setAttribute("tabindex", isSearch ? "0" : "-1");
  els.viewSearch.hidden = !isSearch;

  els.tabDatabase.classList.toggle("on", isDb);
  els.tabDatabase.setAttribute("aria-selected", String(isDb));
  els.tabDatabase.setAttribute("tabindex", isDb ? "0" : "-1");
  els.viewDatabase.hidden = !isDb;

  if (focus) {
    (isId ? els.tabIdentify : isSearch ? els.tabSearch : els.tabDatabase).focus();
  } else if (isSearch && !els.searchInput.value) {
    els.searchInput.focus();
  } else if (isDb) {
    syncDbImportButton();
    syncAddTrackButton();
  }
}

function clearSearchDetail() {
  state.detailSeq += 1;
  revokePreviewBlob();
  els.searchDetail.replaceChildren();
  els.searchDetail.hidden = true;
}

function clearUrlHint() {
  els.urlInput.removeAttribute("aria-invalid");
  els.urlHint.textContent = "";
  els.urlHint.hidden = true;
}

function clearAuthHint() {
  els.authHint.textContent = "";
  els.authHint.hidden = true;
}

function parseTimestampInput(raw) {
  const s = String(raw ?? "").trim();
  if (!s) return 0;
  if (!s.includes(":")) {
    if (!/^\d+(?:\.\d+)?$/.test(s)) return null;
    const n = Number(s);
    return Number.isFinite(n) && n >= 0 ? n : null;
  }
  const parts = s.split(":").map((p) => p.trim());
  if (parts.length !== 2 && parts.length !== 3) return null;
  if (parts.some((p) => p === "" || !/^\d+(?:\.\d+)?$/.test(p))) return null;
  const nums = parts.map(Number);
  if (nums.some((n) => !Number.isFinite(n) || n < 0)) return null;
  if (nums.length === 2) {
    const [mins, secs] = nums;
    if (!Number.isInteger(mins) || secs >= 60) return null;
    return mins * 60 + secs;
  }
  const [hours, mins, secs] = nums;
  if (!Number.isInteger(hours) || !Number.isInteger(mins) || mins >= 60 || secs >= 60) return null;
  return hours * 3600 + mins * 60 + secs;
}

function currentScanOpts() {
  const parsedTs = parseTimestampInput(els.optTimestamp.value);
  return {
    timeline: Boolean(els.optTimeline.checked),
    speed: Boolean(els.optSpeed.checked),
    pitch: Boolean(els.optPitch.checked),
    startSec: parsedTs === null ? NaN : parsedTs,
  };
}

function syncRescanVisibility() {
  const hasInput = Boolean(
    (state.lastMode === "file" && state.lastFile) || (state.lastMode === "url" && state.lastUrl)
  );
  if (!hasInput || !state.lastScanOpts) {
    els.rescanBtn.hidden = true;
    return;
  }
  const cur = currentScanOpts();
  const changed =
    cur.timeline !== state.lastScanOpts.timeline ||
    cur.speed !== state.lastScanOpts.speed ||
    cur.pitch !== state.lastScanOpts.pitch ||
    Math.abs((Number.isFinite(cur.startSec) ? cur.startSec : -1) - state.lastScanOpts.startSec) > 0.05;
  els.rescanBtn.hidden = !changed;
}

function updateScanHereButton() {
  const media = getActiveNativeMedia();
  const canScan =
    media &&
    ((state.lastMode === "file" && Boolean(state.lastFile)) ||
      (state.lastMode === "url" && Boolean(state.lastUrl)));
  if (!canScan) {
    els.clipScanHere.hidden = true;
    return;
  }
  const t = Math.max(0, Number(media.currentTime) || 0);
  els.clipScanHere.textContent = `Identify from ${fmtMmss(t)}`;
  els.clipScanHere.hidden = false;
}

function syncTimestampInputWidth() {
  if (!els.optTimestamp) return;
  const text = els.optTimestamp.value || els.optTimestamp.placeholder || "0:00";
  const widthCh = Math.max(6.5, Math.min(15, text.length + 2.5));
  els.optTimestamp.style.width = `${widthCh}ch`;
}

function formatIdentifyError(rawMsg, statusCode = 0) {
  const msg = String(rawMsg || "").trim();
  const low = msg.toLowerCase();

  if (low.includes("failed to fetch") || low.includes("networkerror") || low.includes("load failed")) {
    return {
      title: "Could not reach the local server",
      body: "Make sure the Yeat Fingerprinter server is running, then refresh the page and try again.",
      detail: msg,
    };
  }
  if (statusCode === 401 || low.includes("api key")) {
    return {
      title: "API key required",
      body: "Enter the server X-API-Key above and try again.",
      detail: msg,
    };
  }
  if (statusCode === 413 || (low.includes("exceeds") && low.includes("mb"))) {
    return {
      title: "File exceeds download limit",
      body: "This file is larger than the server or remote link limit. Download it locally and drop it above, or trim the clip.",
      detail: msg,
    };
  }
  if (low.includes("getaddrinfo") || low.includes("could not resolve") || low.includes("connecterror")) {
    return {
      title: "Could not reach that link",
      body: "Check that the URL is spelled correctly and online, or download the file locally and drop it above.",
      detail: msg,
    };
  }
  if (
    low.includes("may have expired") ||
    low.includes("http 403") ||
    low.includes("http 404") ||
    low.includes("http 410")
  ) {
    return {
      title: "Link is expired or unavailable",
      body: "That attachment or media link returned an expired/missing error (common for older Discord CDN links). Get a fresh link or drop the file directly above.",
      detail: msg,
    };
  }
  if (low.includes("blocked non-public") || low.includes("unsupported url scheme")) {
    return {
      title: "Unsupported or private link",
      body: "Use a public http(s) audio/video link (Discord CDN, direct .mp3/.wav/.mov, pillows.su, imgur.gg, TikTok, X, YouTube, Instagram, or SoundCloud).",
      detail: msg,
    };
  }
  if (low.includes("past end of file") || low.includes("no audio found at timestamp")) {
    return {
      title: "Start timestamp is past the end of this clip",
      body: "Enter an earlier Start at time within the clip's duration and try again.",
      detail: msg,
    };
  }
  if (low.includes("invalid timestamp")) {
    return {
      title: "Invalid start timestamp",
      body: "Use seconds (like 45) or mm:ss (like 1:30) in the Start at field.",
      detail: msg,
    };
  }
  if (low.includes("shorter than 0.5")) {
    return {
      title: "Clip is too short to fingerprint",
      body: "Provide at least 1–2 seconds of clear audio for a reliable match.",
      detail: msg,
    };
  }
  if (low.includes("ffmpeg failed") || low.includes("decode")) {
    return {
      title: "Could not decode this audio or video",
      body: "Make sure the file isn't corrupted or empty, or convert it to MP3 or WAV and drop it again.",
      detail: msg,
    };
  }
  if (low.includes("timed out")) {
    return {
      title: "Audio processing timed out",
      body: "Try a shorter clip or download the media first instead of fetching it from a URL.",
      detail: msg,
    };
  }
  if (low.includes("yt-dlp")) {
    return {
      title: "Could not download audio from this social link",
      body: "The link may require yt-dlp on the server or be private/expired. Upload the file directly instead.",
      detail: msg,
    };
  }
  if (low.includes("requires localhost")) {
    return {
      title: "Microphone requires localhost or HTTPS",
      body: `Open the GUI at http://localhost${location.port ? `:${location.port}` : ""} (or HTTPS) so your browser allows microphone access.`,
      detail: msg,
    };
  }
  if (low.includes("microphone permission") || low.includes("notallowederror") || low.includes("permissiondeniederror")) {
    return {
      title: "Microphone permission blocked",
      body: "Allow microphone access for this site in your browser's address bar or privacy settings, then click Listen with Mic again.",
      detail: msg,
    };
  }
  if (low.includes("no microphone") || low.includes("notfounderror")) {
    return {
      title: "No microphone found",
      body: "Connect or enable a microphone input device in your system settings and try again.",
      detail: msg,
    };
  }
  if (low.includes("in use by another app") || low.includes("notreadableerror")) {
    return {
      title: "Microphone is busy",
      body: "Close any other app holding exclusive access to your microphone, or pick a different input device, then try again.",
      detail: msg,
    };
  }
  if (statusCode >= 500) {
    return {
      title: "Server error while identifying",
      body: "Check the server terminal output and try again.",
      detail: msg,
    };
  }
  return {
    title: "Could not identify this clip",
    body: "Double-check the file or link and try again.",
    detail: msg,
  };
}

function renderIdentifyError(rawMsg, statusCode = 0) {
  const err = formatIdentifyError(rawMsg, statusCode);
  const parts = [
    el("p", { className: "notice-title", textContent: err.title }),
    el("p", { className: "notice-body", textContent: err.body }),
  ];
  if (err.detail && err.detail !== err.body) {
    parts.push(
      el("details", { className: "error-details" }, [
        el("summary", { textContent: "Technical details" }),
        el("code", { textContent: err.detail }),
      ])
    );
  }
  els.identifyError.replaceChildren(...parts);
  els.identifyError.hidden = false;
  announce(err.title);
}

function applyHealthData(data) {
  state.authRequired = Boolean(data.auth_required);
  els.apiKeyBtn.hidden = !state.authRequired;
  if (state.authRequired && !state.apiKey) {
    els.authBanner.hidden = false;
  }

  const clipCount = Number(data.indexed_clips || 0);
  const songCount = Number(data.unique_songs || 0);
  const relCount = Number(data.released_clips || 0);
  const unrelCount = Number(data.unreleased_clips || 0);
  state.indexedClips = clipCount;

  const clips = clipCount.toLocaleString();
  const songs = songCount.toLocaleString();
  const idxShort = data.fast_index_ready ? "Fast index" : "SQLite";
  const idxDetail = data.fast_index_ready
    ? `CSR v${data.fast_index_version || 2} memory-mapped index`
    : "SQLite fallback index";
  els.healthDot.className = `status-dot ${clipCount === 0 ? "warn" : data.fast_index_ready ? "ok" : "warn"}`;
  els.healthText.textContent = clipCount === 0 ? "No DB loaded" : `${clips} clips · ${idxShort}`;
  els.healthPill.title = clipCount === 0
    ? "Import a pre-built snapshot in the Database tab"
    : `${clips} indexed clips (${idxDetail})`;
  els.footStats.textContent =
    clipCount === 0
      ? "No database loaded yet"
      : `${songs} unique songs · ${relCount.toLocaleString()} released & ${unrelCount.toLocaleString()} unreleased clips`;

  els.emptyDbBanner.hidden = clipCount > 0;
  els.dbReplaceConfirmWrap.hidden = clipCount === 0;
  els.dbStatusSummary.textContent =
    clipCount === 0
      ? "No local database loaded yet. Import a .db.xz, .zip, or .db snapshot below."
      : `Loaded: ${songs} unique songs (${clips} clips · ${relCount.toLocaleString()} released, ${unrelCount.toLocaleString()} unreleased)${data.fast_index_ready ? ` · CSR v${data.fast_index_version || 2} (${Number(data.fast_index_size_mb || 0).toFixed(1)} MB)` : ""}`;
  syncDbImportButton();

  if (data.last_sync_at) {
    const dt = new Date(data.last_sync_at);
    if (!Number.isNaN(dt.getTime())) {
      els.syncMeta.textContent = `Synced ${dt.toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" })}`;
    }
  } else {
    els.syncMeta.textContent = "";
  }
}

async function fetchHealth() {
  try {
    const res = await fetch("./health");
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    applyHealthData(data);
  } catch {
    els.healthDot.className = "status-dot err";
    els.healthText.textContent = "Server offline";
    els.dbStatusSummary.textContent = "Server offline — start the local server to import or edit the database.";
  }
}

function handleUnauthorized() {
  state.authRequired = true;
  els.apiKeyBtn.hidden = false;
  els.authBanner.hidden = false;
  els.apiKeyInput.focus();
}

function formatModBadges(speedFactor, pitchSemitones) {
  const badges = [];
  const spd = Number(speedFactor) || 1.0;
  const pit = Number(pitchSemitones) || 0.0;
  if (Math.abs(spd - 1.0) >= 0.01) {
    badges.push(`~${spd.toFixed(2)}x ${spd > 1 ? "sped up" : "slowed"}`);
  }
  if (Math.abs(pit) >= 0.5) {
    const sign = pit > 0 ? "+" : "";
    badges.push(`~${sign}${pit.toFixed(0)} st pitched`);
  }
  return badges;
}

function buildCopySummary(track, context = {}) {
  const p = track.parsed || {};
  const lines = [];
  const title = p.title || track.name || "Unknown";
  lines.push(`${p.artist || "Yeat"} - ${title}${p.version_tag ? ` [${p.version_tag}]` : ""}`);
  if (p.features?.length) lines.push(`Featured: ${p.features.join(", ")}`);
  if (p.producers?.length) lines.push(`Produced by: ${p.producers.join(", ")}`);
  if (p.alt_names?.length) lines.push(`AKA: ${p.alt_names.join(", ")}`);
  const metaParts = [];
  if (hasDistinctRecordingEra(track)) {
    const rec = String(track.recording_era ?? p.recording_era ?? "").trim();
    metaParts.push(`Recording Era: ${rec}`, `Release Era: ${track.era}`);
  } else if (track.era) {
    metaParts.push(track.era);
  }
  if (track.sheet_tab) metaParts.push(`${track.sheet_tab}${track.sheet_row ? ` #${track.sheet_row}` : ""}`);
  if (context.accuracyPct !== undefined) metaParts.push(`${fmtPct(context.accuracyPct)} match`);
  if (track.match_time_sec !== undefined && context.isIdentify) metaParts.push(`@ ${fmtMmss(track.match_time_sec)}`);
  if (metaParts.length) lines.push(metaParts.join(" · "));
  if (p.og_filename) lines.push(`${p.og_filename_label || "OG Filename"}: ${p.og_filename}`);
  if (track.leak_date) {
    const dLbl = (track.sheet_tab || "").toLowerCase() === "released" ? "Release Date" : "Leak Date";
    lines.push(`${dLbl}: ${track.leak_date}`);
  }
  if (track.primary_url) lines.push(`Audio: ${track.primary_url}`);
  if (track.sheet_url) lines.push(`Tracker: ${track.sheet_url}`);
  return lines.join("\n");
}

function parseFilenameFromCD(cdHeader, fallback) {
  if (!cdHeader) return fallback;
  const star = /filename\*\s*=\s*(?:UTF-8''|utf-8'')([^;]+)/.exec(cdHeader);
  if (star) {
    try {
      return decodeURIComponent(star[1].trim().replace(/^"|"$/g, ""));
    } catch {
      /* fallback below */
    }
  }
  const plain = /filename\s*=\s*"?([^";]+)"?/.exec(cdHeader);
  if (plain) return plain[1].trim();
  return fallback;
}

async function triggerTrackDownload(trackId, btn, subLabel) {
  const defaultText = "Download Audio";
  const textSpan = btn.querySelector(".dl-btn-text");
  const iconWrap = btn.querySelector(".dl-btn-icon");
  const subSpan = btn.querySelector(".btn-download-sub");

  btn.disabled = true;
  btn.classList.remove("done");
  if (textSpan) textSpan.textContent = "Preparing...";

  try {
    const res = await fetch(`./api/tracks/${encodeURIComponent(trackId)}/download`, {
      headers: apiHeaders(),
    });
    if (res.status === 401) {
      handleUnauthorized();
      throw new Error("Enter API key first.");
    }
    if (!res.ok) {
      let msg = `Download failed (HTTP ${res.status})`;
      try {
        const err = await res.json();
        if (err?.detail) msg = err.detail;
      } catch {
        /* ignore */
      }
      throw new Error(msg);
    }

    const totalBytes = Number(res.headers.get("content-length") || 0);
    const filename = parseFilenameFromCD(
      res.headers.get("content-disposition"),
      `yeat_track_${trackId}.bin`
    );

    const reader = res.body?.getReader();
    let blob;
    if (reader) {
      const chunks = [];
      let received = 0;
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        if (value) {
          chunks.push(value);
          received += value.length;
          if (textSpan) {
            textSpan.textContent = totalBytes
              ? `Downloading ${fmtBytes(received)} / ${fmtBytes(totalBytes)}`
              : `Downloading ${fmtBytes(received)}`;
          }
        }
      }
      blob = new Blob(chunks, {
        type: res.headers.get("content-type") || "application/octet-stream",
      });
    } else {
      blob = await res.blob();
    }

    const objUrl = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = objUrl;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(objUrl), 5000);

    btn.classList.add("done");
    if (iconWrap) iconWrap.replaceChildren(ICONS.check());
    if (textSpan) textSpan.textContent = "Downloaded";
    showToast(`Saved ${filename}`, "ok");
    announce(`Downloaded ${filename}`);
    setTimeout(() => {
      btn.classList.remove("done");
      if (iconWrap) iconWrap.replaceChildren(ICONS.download());
      if (textSpan) textSpan.textContent = defaultText;
      if (subSpan && subLabel) subSpan.textContent = subLabel;
    }, 2400);
  } catch (err) {
    showToast(err?.message || "Download failed", "err");
    if (iconWrap) iconWrap.replaceChildren(ICONS.download());
    if (textSpan) textSpan.textContent = defaultText;
  } finally {
    btn.disabled = false;
  }
}

function buildPreviewPlayer(track, matchTimeSec, totalDurHint, mode = "identify") {
  const trackId = Number(track.track_id || track.id || 0);
  const audio = document.createElement("audio");
  audio.preload = "none";

  const playLabel = mode === "search" ? "Play tracker audio preview" : "Play matched track preview";
  const pauseLabel = mode === "search" ? "Pause tracker audio preview" : "Pause matched track preview";
  const defaultCaption = track.parsed?.leaked_master
    ? `Preview via ${track.parsed.leaked_master.label}`
    : track.parsed?.download_label === "Physical Release Rip"
      ? "Preview via Physical Release Rip"
      : mode === "search"
        ? "Tracker audio preview"
        : "Matched tracker audio preview";

  const playBtn = el(
    "button",
    {
      className: "preview-play",
      type: "button",
      title: playLabel,
      "aria-label": playLabel,
      "aria-pressed": "false",
    },
    [ICONS.play()]
  );

  const seek = el("input", {
    className: "preview-seek",
    type: "range",
    min: "0",
    max: String(Math.max(1, Number(totalDurHint) || 180)),
    step: "0.1",
    value: "0",
    "aria-label": "Preview playback position",
  });

  const tick = el("span", { className: "match-tick", "aria-hidden": "true", hidden: true });
  const seekWrap = el("div", { className: "preview-seek-wrap" }, [seek, tick]);
  const timeEl = el("span", {
    className: "preview-time",
    textContent: `0:00 / ${totalDurHint ? fmtMmss(totalDurHint) : "--:--"}`,
  });

  const vol = el("input", {
    className: "preview-vol",
    type: "range",
    min: "0",
    max: "1",
    step: "0.01",
    value: "0.85",
    "aria-label": "Preview volume",
  });
  const volPctEl = el("span", { className: "preview-vol-pct", textContent: "85%" });
  const volWrap = el("div", { className: "preview-vol-wrap" }, [vol, volPctEl]);
  audio.volume = 0.85;

  function updateVolDisplay() {
    const pct = audio.muted ? 0 : Math.round((Number(audio.volume) || 0) * 100);
    volPctEl.textContent = `${pct}%`;
    vol.title = `Volume ${pct}%`;
  }
  updateVolDisplay();

  const muteBtn = el(
    "button",
    {
      className: "preview-mute",
      type: "button",
      title: "Mute preview",
      "aria-label": "Mute preview",
      "aria-pressed": "false",
    },
    [ICONS.volume()]
  );

  const captionEl = el("span", { className: "muted", textContent: defaultCaption });

  let loaded = false;
  let pendingSeek = null;

  function updateTick() {
    const dur =
      Number.isFinite(audio.duration) && audio.duration > 0
        ? audio.duration
        : Number(totalDurHint) || 0;
    if (matchTimeSec !== null && matchTimeSec > 0 && dur > 0) {
      const pct = Math.min(99, Math.max(1, (matchTimeSec / dur) * 100));
      tick.style.left = `${pct}%`;
      tick.hidden = false;
    } else {
      tick.hidden = true;
    }
  }
  updateTick();

  async function ensureLoaded() {
    if (loaded && state.activePreviewTrackId === trackId) return true;
    revokePreviewBlob();
    playBtn.disabled = true;
    captionEl.textContent = "Loading preview audio...";
    try {
      if (state.authRequired && state.apiKey) {
        const res = await fetch(`./api/tracks/${encodeURIComponent(trackId)}/stream`, {
          headers: apiHeaders(),
        });
        if (res.status === 401) {
          handleUnauthorized();
          throw new Error("API key required.");
        }
        if (!res.ok) throw new Error(`Preview unavailable (HTTP ${res.status})`);
        const blob = await res.blob();
        state.previewBlobUrl = URL.createObjectURL(blob);
        audio.src = state.previewBlobUrl;
      } else {
        audio.src = `./api/tracks/${encodeURIComponent(trackId)}/stream`;
      }
      state.activePreviewTrackId = trackId;
      state.activePreviewAudio = audio;
      loaded = true;
      return true;
    } catch (err) {
      captionEl.textContent = defaultCaption;
      showToast(err?.message || "Could not load audio preview", "err");
      return false;
    } finally {
      playBtn.disabled = false;
    }
  }

  audio.addEventListener("loadedmetadata", () => {
    if (Number.isFinite(audio.duration) && audio.duration > 0) {
      seek.max = String(audio.duration);
      updateTick();
      timeEl.textContent = `${fmtMmss(audio.currentTime)} / ${fmtMmss(audio.duration)}`;
    }
    if (pendingSeek !== null) {
      audio.currentTime = Math.min(pendingSeek, Math.max(0, (audio.duration || pendingSeek) - 0.1));
      pendingSeek = null;
    }
    captionEl.textContent = defaultCaption;
  });

  audio.addEventListener("waiting", () => {
    if (!audio.paused) captionEl.textContent = "Buffering...";
  });

  audio.addEventListener("canplay", () => {
    if (captionEl.textContent === "Loading preview audio..." || captionEl.textContent === "Buffering...") {
      captionEl.textContent = defaultCaption;
    }
  });

  audio.addEventListener("timeupdate", () => {
    const dur =
      Number.isFinite(audio.duration) && audio.duration > 0
        ? audio.duration
        : Number(totalDurHint) || 0;
    seek.value = String(audio.currentTime || 0);
    timeEl.textContent = `${fmtMmss(audio.currentTime)} / ${dur > 0 ? fmtMmss(dur) : "--:--"}`;
  });

  audio.addEventListener("play", () => {
    if (!els.localAudio.paused) els.localAudio.pause();
    if (!els.localVideo.paused) els.localVideo.pause();
    playBtn.replaceChildren(ICONS.pause());
    playBtn.setAttribute("aria-label", pauseLabel);
    playBtn.setAttribute("aria-pressed", "true");
    playBtn.title = pauseLabel;
    captionEl.textContent = defaultCaption;
  });

  const setPausedUI = () => {
    playBtn.replaceChildren(ICONS.play());
    playBtn.setAttribute("aria-label", playLabel);
    playBtn.setAttribute("aria-pressed", "false");
    playBtn.title = playLabel;
  };
  audio.addEventListener("pause", setPausedUI);
  audio.addEventListener("ended", setPausedUI);
  audio.addEventListener("error", () => {
    setPausedUI();
    captionEl.textContent = defaultCaption;
    showToast("Could not stream preview audio from upstream host.", "err");
  });

  playBtn.addEventListener("click", async () => {
    if (!audio.paused) {
      audio.pause();
      return;
    }
    const ok = await ensureLoaded();
    if (!ok) return;
    try {
      await audio.play();
    } catch {
      /* handled by error event */
    }
  });

  seek.addEventListener("input", () => {
    const val = Number(seek.value) || 0;
    if (loaded && audio.readyState >= 1) {
      audio.currentTime = val;
    } else {
      pendingSeek = val;
      const dur = Number(totalDurHint) || 0;
      timeEl.textContent = `${fmtMmss(val)} / ${dur > 0 ? fmtMmss(dur) : "--:--"}`;
    }
  });

  vol.addEventListener("input", () => {
    audio.volume = Number(vol.value);
    if (audio.volume > 0 && audio.muted) {
      audio.muted = false;
      muteBtn.replaceChildren(ICONS.volume());
      muteBtn.setAttribute("aria-pressed", "false");
      muteBtn.setAttribute("aria-label", "Mute preview");
    }
    updateVolDisplay();
  });

  muteBtn.addEventListener("click", () => {
    audio.muted = !audio.muted;
    muteBtn.replaceChildren(audio.muted ? ICONS.muted() : ICONS.volume());
    muteBtn.setAttribute("aria-pressed", String(audio.muted));
    muteBtn.setAttribute("aria-label", audio.muted ? "Unmute preview" : "Mute preview");
    muteBtn.title = audio.muted ? "Unmute preview" : "Mute preview";
    updateVolDisplay();
  });

  const footChildren = [captionEl];

  if (matchTimeSec !== null && matchTimeSec >= 1) {
    const tsText = fmtMmss(matchTimeSec);
    const jumpBtn = el("button", {
      className: "chip",
      type: "button",
      title: `Jump to matched timestamp (${tsText})`,
      textContent: `Jump to ${tsText}`,
      onClick: async () => {
        pendingSeek = matchTimeSec;
        const ok = await ensureLoaded();
        if (!ok) return;
        if (audio.readyState >= 1) {
          audio.currentTime = Math.min(matchTimeSec, Math.max(0, (audio.duration || matchTimeSec) - 0.1));
          pendingSeek = null;
        }
        try {
          await audio.play();
        } catch {
          /* ignore */
        }
      },
    });
    footChildren.push(jumpBtn);
  }

  return el("div", { className: "preview-player" }, [
    el("div", { className: "preview-controls" }, [playBtn, seekWrap, timeEl, volWrap, muteBtn]),
    el("div", { className: "preview-foot" }, footChildren),
    audio,
  ]);
}

function buildMatchSwitcher(candidates, selectedIdx, isMatched, onSelect) {
  if (!Array.isArray(candidates) || candidates.length <= 1) return null;

  const primaryTabs = [];
  const overflowItems = [];

  candidates.forEach((cand, idx) => {
    const pct = Number(cand.accuracy_pct) || 0;
    const eligible = isMatched ? idx === 0 || pct >= 10 : true;
    if (eligible && primaryTabs.length < MAX_INLINE_MATCH_TABS) {
      primaryTabs.push({ cand, idx });
    } else {
      overflowItems.push({ cand, idx });
    }
  });

  const selectedInOverflow = overflowItems.some((item) => item.idx === selectedIdx);
  const labelText = isMatched
    ? `Multiple versions / candidates (${candidates.length})`
    : `Closest low-confidence candidates (${candidates.length})`;

  const headChildren = [el("span", { className: "match-switcher-label", textContent: labelText })];

  // Show overflow dropdown ONLY for real candidates not already shown as inline tabs
  if (overflowItems.length > 0) {
    const dropdown = el("select", {
      className: "match-dropdown",
      "aria-label": "More matching candidates",
    });
    const placeholder = el("option", {
      value: "",
      disabled: true,
      hidden: true,
      textContent: `More matches (+${overflowItems.length})`,
    });
    if (!selectedInOverflow) placeholder.selected = true;
    dropdown.appendChild(placeholder);

    for (const { cand, idx } of overflowItems) {
      const tabShort = (cand.sheet_tab || "").toLowerCase() === "released" ? "REL" : "UNREL";
      const title = cand.parsed?.title || cand.name || "Unknown";
      const ver = cand.parsed?.version_tag ? ` [${cand.parsed.version_tag}]` : "";
      const opt = el("option", {
        value: String(idx),
        textContent: `#${idx + 1} ${title}${ver} · ${formatCompactEra(cand)} · ${tabShort} · ${fmtPct(cand.accuracy_pct)}`,
      });
      if (idx === selectedIdx) opt.selected = true;
      dropdown.appendChild(opt);
    }
    dropdown.addEventListener("change", () => {
      if (dropdown.value !== "") {
        onSelect(Number(dropdown.value), ".match-dropdown");
      }
    });
    headChildren.push(dropdown);
  }

  const tabsRow = el("div", {
    className: "match-tabs",
    role: "tablist",
    "aria-label": "Top match candidates",
  });

  primaryTabs.forEach(({ cand, idx }, tabPos) => {
    const isRel = (cand.sheet_tab || "").toLowerCase() === "released";
    const tabTitle = cand.parsed?.title || cand.name || "Unknown";
    const ver = cand.parsed?.version_tag ? ` [${cand.parsed.version_tag}]` : "";
    const isSelected = idx === selectedIdx;
    const isTabStop = isSelected || (selectedInOverflow && tabPos === 0);
    const btn = el(
      "button",
      {
        type: "button",
        role: "tab",
        tabindex: isTabStop ? "0" : "-1",
        "aria-selected": String(isSelected),
        "aria-controls": "match-tabpanel",
        className: `match-tab${isSelected ? " on" : ""}`,
        onClick: () => onSelect(idx, ".match-tab.on"),
      },
      [
        makeCoverElement(cand.parsed?.cover_url, cand.era, "match-tab-art", "match-tab-mono", ""),
        el("span", { className: "match-tab-copy" }, [
          el("span", { className: "match-tab-rank", textContent: `#${idx + 1}` }),
          el("span", { className: "match-tab-title", textContent: `${tabTitle}${ver}` }),
          el("span", {
            className: `match-tab-badge ${isRel ? "rel" : "unrel"}`,
            textContent: isRel ? "REL" : "UNREL",
          }),
          el("span", { className: "match-tab-pct", textContent: fmtPct(cand.accuracy_pct) }),
        ]),
      ]
    );
    tabsRow.appendChild(btn);
  });

  tabsRow.addEventListener("keydown", (e) => {
    handleTablistArrowKeys(e, tabsRow, ".match-tab", (nextPos) => {
      const target = primaryTabs[nextPos];
      if (target) onSelect(target.idx, ".match-tab.on");
    });
  });

  return el("div", { className: "match-switcher" }, [
    el("div", { className: "match-switcher-head" }, headChildren),
    tabsRow,
  ]);
}

function renderTrackCard(track, opts = {}) {
  const {
    mode = "identify", // "identify" | "timeline" | "search"
    isMatched = true,
    responseMeta = null,
    candidates = null,
    selectedCandidateIdx = 0,
    onSelectCandidate = null,
    onSelectClip = null,
    headerExtra = null,
  } = opts;

  const p = track.parsed || {};
  const isRel = (track.sheet_tab || "Unreleased").toLowerCase() === "released";
  const trackId = Number(track.track_id || track.id || 0);
  const matchedId = Number(track.matched_track_id || trackId);
  // The scores belong to the clip that matched, not to another clip picked from the dropdown.
  const isOtherClip = matchedId !== trackId;
  const card = el("article", { className: "result-card" });

  if (headerExtra) card.appendChild(headerExtra);

  if (candidates && candidates.length > 1 && onSelectCandidate) {
    const switcher = buildMatchSwitcher(candidates, selectedCandidateIdx, isMatched, onSelectCandidate);
    if (switcher) card.appendChild(switcher);
  }

  const panelWrap = el("div", {
    id: candidates && candidates.length > 1 ? "match-tabpanel" : undefined,
    role: candidates && candidates.length > 1 ? "tabpanel" : undefined,
  });

  if (mode === "identify" && !isMatched) {
    panelWrap.appendChild(
      el("div", {
        className: "notice warn",
        style: "margin-top:0;margin-bottom:14px",
        textContent:
          "No confident match met the threshold. Showing the closest candidate below — try enabling Speed/Pitch search or Timeline mode if this is a longer recording.",
      })
    );
  }

  // Status pills
  const dbState = getDbState(track);
  const statusItems = [];
  if (isOtherClip) {
    statusItems.push(el("span", { className: "outcome-pill browse", textContent: "OTHER CLIP OF THIS SONG" }));
  } else if (mode === "identify" || mode === "timeline") {
    const conf = String(track.confidence || (isMatched ? "medium" : "low")).toLowerCase();
    const outcomeLabel =
      mode === "timeline"
        ? `SEGMENT · ${fmtPct(track.accuracy_pct)} ${conf.toUpperCase()}`
        : isMatched
          ? `MATCHED · ${fmtPct(track.accuracy_pct)} ${conf.toUpperCase()} CONFIDENCE`
          : `LOW CONFIDENCE · ${fmtPct(track.accuracy_pct)}`;
    statusItems.push(el("span", { className: `outcome-pill ${conf}`, textContent: outcomeLabel }));
  } else {
    statusItems.push(el("span", { className: "outcome-pill browse", textContent: "TRACKER ENTRY" }));
    statusItems.push(makeDbStatusChip(track));
  }

  statusItems.push(
    el("span", {
      className: `pill ${isRel ? "released" : "unreleased"}`,
      textContent: `${track.sheet_tab || "Unreleased"}${track.sheet_row ? ` · Row #${track.sheet_row}` : ""}`,
    })
  );
  if (p.tier_badge) {
    statusItems.push(el("span", { className: "pill tier", textContent: p.tier_badge }));
  }
  if (responseMeta) {
    for (const mod of formatModBadges(responseMeta.speed_factor, responseMeta.pitch_semitones)) {
      statusItems.push(el("span", { className: "pill mod", textContent: mod }));
    }
  }

  const bodyChildren = [
    el("p", { className: "result-status" }, statusItems),
    el("div", { className: "result-title-row" }, [
      el("h2", { className: "result-title", textContent: p.title || track.name || "Unknown" }),
      p.version_tag ? el("span", { className: "version-tag", textContent: p.version_tag }) : null,
    ]),
    el("p", { className: "result-meta-line" }, [
      el("span", { textContent: "Artist: " }),
      el("strong", { textContent: p.artist || "Yeat" }),
    ]),
  ];
  if (p.features?.length) {
    bodyChildren.push(
      el("p", { className: "result-meta-line" }, [
        el("span", { textContent: "Featured: " }),
        el("strong", { textContent: p.features.join(", ") }),
      ])
    );
  }
  if (p.producers?.length) {
    bodyChildren.push(
      el("p", { className: "result-meta-line" }, [
        el("span", { textContent: "Produced by: " }),
        el("strong", { textContent: p.producers.join(", ") }),
      ])
    );
  }
  if (p.alt_names?.length) {
    bodyChildren.push(
      el("p", { className: "result-meta-line" }, [
        el("span", {
          textContent:
            p.alt_names.length === 1 ? "Alternate name: " : "Alternate names: ",
        }),
        el("strong", { textContent: p.alt_names.join(", ") }),
      ])
    );
  }
  if (hasDistinctRecordingEra(track)) {
    const recEra = String(track.recording_era ?? p.recording_era ?? "").trim();
    bodyChildren.push(
      el("p", { className: "result-meta-line" }, [
        el("span", { textContent: "Recording Era: " }),
        el("strong", { textContent: recEra }),
      ]),
      el("p", { className: "result-meta-line" }, [
        el("span", { textContent: "Release Era: " }),
        el("strong", { textContent: track.era }),
      ])
    );
  } else if (track.era) {
    bodyChildren.push(
      el("p", { className: "result-meta-line" }, [
        el("span", { textContent: "Era: " }),
        el("strong", { textContent: track.era }),
      ])
    );
  }

  const coverEraLabel =
    String(track.era || "").trim() ||
    (isRel ? String(track.recording_era ?? p.recording_era ?? "").trim() : "");

  panelWrap.appendChild(
    el("div", { className: "result-top" }, [
      el("div", { className: "cover-wrap" }, [
        el("div", { className: "cover-mono cover-under", textContent: eraInitials(coverEraLabel) }),
        p.cover_url
          ? makeCoverElement(p.cover_url, coverEraLabel, "cover", "cover-mono", `${coverEraLabel || ""} cover`, true)
          : null,
      ]),
      el("div", { className: "result-body" }, bodyChildren),
    ])
  );

  // Actions block
  const actionsRow = el("div", { className: "actions-row" });
  const effectiveTrackId = Number(
    trackId > 0
      ? trackId
      : dbState === "linked_in_db" && track.same_audio_release
        ? track.linked_track_id || 0
        : 0
  );
  const canDownloadEffective =
    effectiveTrackId > 0 &&
    (Boolean(p.downloadable) || (dbState === "linked_in_db" && Boolean(track.same_audio_release)));

  if (mode === "search" && dbState === "not_in_db") {
    if (track.can_fetch) {
      const addBtn = el("button", { className: "btn solid", type: "button" }, [
        ICONS.download(),
        el("span", { textContent: "Try Adding to Database" }),
      ]);
      addBtn.addEventListener("click", () => tryFetchTrackIntoDb(track, addBtn));
      actionsRow.appendChild(addBtn);
    }
    const uploadBtn = el("button", { className: "btn", type: "button" }, [
      el("span", { textContent: "Upload Local File" }),
    ]);
    uploadBtn.addEventListener("click", () => {
      state.addSelectedEntry = track;
      renderSelectedTrackerEntry();
      switchTab("database");
      els.addAudioDrop.focus();
    });
    actionsRow.appendChild(uploadBtn);
  }
  if (canDownloadEffective) {
    const dlLabel = p.download_label || "Original File";
    const dlBtn = el("button", { className: "btn-download", type: "button" }, [
      el("span", { className: "dl-btn-icon" }, [ICONS.download()]),
      el("span", { className: "dl-btn-text", textContent: "Download Audio" }),
      el("span", { className: "btn-download-sub", textContent: dlLabel }),
    ]);
    dlBtn.addEventListener("click", () => triggerTrackDownload(effectiveTrackId, dlBtn, dlLabel));
    actionsRow.appendChild(dlBtn);
  }

  const sheetHref = safeHttpUrl(track.sheet_url);
  if (sheetHref) {
    actionsRow.appendChild(
      el(
        "a",
        { className: "btn", href: sheetHref, target: "_blank", rel: "noopener noreferrer" },
        [ICONS.external(), el("span", { textContent: `Open on Tracker${track.sheet_row ? ` (#${track.sheet_row})` : ""}` })]
      )
    );
  }

  const copyBtn = el("button", { className: "btn", type: "button" }, [
    ICONS.copy(),
    el("span", { textContent: "Copy Info" }),
  ]);
  copyBtn.addEventListener("click", () =>
    copyText(
      buildCopySummary(track, {
        accuracyPct: isOtherClip ? undefined : track.accuracy_pct,
        isIdentify: !isOtherClip && (mode === "identify" || mode === "timeline"),
      }),
      copyBtn,
      "Copy Info",
      true
    )
  );
  actionsRow.appendChild(copyBtn);

  const actionsBlock = el("div", { className: "actions-block" }, [actionsRow]);

  if (Array.isArray(p.clips) && p.clips.length > 1 && onSelectClip) {
    const selectId = `clip-select-${mode}-${trackId}`;
    const clipSelect = el("select", {
      id: selectId,
      className: "clip-select",
      "aria-label": "Select clip or snippet",
    });
    p.clips.forEach((clip, cIdx) => {
      const isCurrent = Number(clip.track_id) === trackId;
      const parts = [
        `Clip ${clip.link_index || cIdx + 1} of ${clip.link_count || p.clips.length}`,
        clip.available_length || null,
        clip.duration_sec ? fmtMmss(clip.duration_sec) : null,
      ].filter(Boolean);
      const label = `${parts.join(" · ")}${Number(clip.track_id) === matchedId && mode === "identify" ? " (Matched)" : ""}`;
      clipSelect.appendChild(
        el("option", {
          value: String(clip.track_id),
          textContent: label,
          selected: isCurrent,
        })
      );
    });
    clipSelect.addEventListener("change", () => {
      const chosenId = Number(clipSelect.value);
      if (chosenId > 0) onSelectClip(chosenId, ".clip-select");
    });
    actionsBlock.appendChild(
      el("div", { className: "clips-row clip-select-wrap" }, [
        el("label", { className: "clips-label", for: selectId, textContent: `${p.clips.length} clips:` }),
        clipSelect,
      ])
    );
  }

  if (Array.isArray(p.links) && p.links.length > 0) {
    const linksRow = el("div", { className: "platform-links" });
    for (const ln of p.links) {
      const href = safeHttpUrl(ln.url);
      if (!href) continue;
      const cls = `platform-pill ${ln.platform || "web"}${ln.kind === "direct" ? " direct" : ""}`;
      linksRow.appendChild(
        el(
          "a",
          { className: cls, href, target: "_blank", rel: "noopener noreferrer" },
          [el("span", { textContent: ln.label || ln.platform }), ICONS.external()]
        )
      );
    }
    if (linksRow.childElementCount > 0) actionsBlock.appendChild(linksRow);
  }

  panelWrap.appendChild(actionsBlock);

  if (p.leaked_master) {
    const lm = p.leaked_master;
    const mHref = safeHttpUrl(lm.sheet_url);
    const metaTag = [lm.quality && lm.quality !== "Not Available" ? lm.quality : null].filter(Boolean).join(" · ");
    const lmLabel = `${lm.name}${lm.sheet_row ? ` (Row #${lm.sheet_row}` : ""}${metaTag ? (lm.sheet_row ? ` · ${metaTag})` : ` (${metaTag})`) : lm.sheet_row ? ")" : ""}`;
    const calloutParts = [
      el("span", {
        textContent: lm.same_audio
          ? "Indexed audio matches Unreleased export:"
          : "Direct download sourced from 1:1 Unreleased export:",
      }),
    ];
    if (lm.sheet_row > 0) {
      const openBtn = el("button", {
        type: "button",
        className: "related-source-btn",
        textContent: lmLabel,
        onClick: () =>
          openTrackerEntry("Unreleased", lm.sheet_row, 0, {
            switchToSearch: mode !== "search",
          }),
      });
      calloutParts.push(openBtn);
    } else {
      calloutParts.push(el("strong", { textContent: lm.name }));
    }
    if (mHref) {
      calloutParts.push(
        el("a", {
          href: mHref,
          target: "_blank",
          rel: "noopener noreferrer",
          className: "related-source-ext",
          textContent: "Tracker",
        })
      );
    }
    panelWrap.appendChild(el("div", { className: "related-source-callout" }, calloutParts));
  }

  if (canDownloadEffective && (Boolean(p.streamable) || (dbState === "linked_in_db" && Boolean(track.same_audio_release)))) {
    const mTime = !isOtherClip && (mode === "identify" || mode === "timeline") ? Number(track.match_time_sec) || 0 : null;
    const playerTrack = effectiveTrackId === trackId ? track : { ...track, track_id: effectiveTrackId };
    panelWrap.appendChild(buildPreviewPlayer(playerTrack, mTime, track.duration_sec, mode));
  }

  // 5-column Telemetry Strip (identify & timeline modes)
  if (!isOtherClip && (mode === "identify" || mode === "timeline") && responseMeta) {
    const spd = Number(responseMeta.speed_factor) || 1.0;
    const pit = Number(responseMeta.pitch_semitones) || 0.0;
    const clipOff = Number(responseMeta.clip_offset_sec) || 0.0;
    const stats = el("dl", { className: "stats" }, [
      el("div", { title: "Overall acoustic fingerprint match confidence." }, [
        el("dt", { textContent: "Accuracy" }),
        el("dd", { textContent: fmtPct(track.accuracy_pct) }),
      ]),
      el("div", { title: "Timestamp inside the matched tracker song (plus where in your clip the match starts)." }, [
        el("dt", { textContent: "Matched At" }),
        el("dd", {}, [
          fmtMmss(track.match_time_sec),
          clipOff >= 1 ? el("small", { textContent: `clip ${fmtMmss(clipOff)}` }) : null,
        ]),
      ]),
      el("div", { title: "Time-aligned acoustic landmark matches confirming the offset." }, [
        el("dt", { textContent: "Aligned Hits" }),
        el("dd", {}, [
          String(track.aligned_hits ?? 0),
          track.exact_hits !== undefined
            ? el("small", { textContent: `${track.exact_hits} exact` })
            : null,
        ]),
      ]),
      el("div", { title: "Detected playback speed multiplier and pitch shift in semitones." }, [
        el("dt", { textContent: "Speed / Pitch" }),
        el("dd", { textContent: `${spd.toFixed(2)}x · ${pit > 0 ? "+" : ""}${pit.toFixed(0)}st` }),
      ]),
      el("div", { title: "Time spent matching against the local audio index." }, [
        el("dt", { textContent: "Lookup Time" }),
        el("dd", { textContent: `${Math.round(Number(responseMeta.elapsed_ms) || 0)} ms` }),
      ]),
    ]);
    panelWrap.appendChild(stats);
  } else {
    panelWrap.appendChild(
      el("div", { style: "margin-top:16px;border-top:1px solid var(--line-soft);padding-top:14px" })
    );
  }

  // Deduplicated primary Tracker Information grid
  panelWrap.appendChild(el("h3", { className: "section-title", textContent: "Tracker Information" }));

  const lengthVal = (() => {
    const parts = [];
    if (track.track_length) parts.push(track.track_length);
    if (track.duration_sec) {
      const dec = fmtMmss(track.duration_sec);
      if (!track.track_length || dec !== track.track_length) parts.push(`(${dec} indexed)`);
    }
    return parts.join(" ") || "Unknown";
  })();

  const qualityDisplay = (() => {
    const q = String(track.quality || "").trim();
    if (!q) return "Unknown";
    if (isRel && q.toLowerCase() === "yes") return "On Streaming";
    if (isRel && q.toLowerCase() === "no") return "Not on Streaming";
    return q;
  })();

  const primaryFields = [
    ["Track Type", track.track_type || "Unknown"],
    ["Available Length", track.available_length || "Unknown"],
    [isRel ? "Streaming" : "Quality", qualityDisplay],
    ["Track Length", lengthVal],
  ];
  if (track.leak_date) {
    primaryFields.push([isRel ? "Release Date" : "Leak Date", track.leak_date]);
  }

  const grid = el("dl", { className: "song-info-grid" });
  for (const [label, value] of primaryFields) {
    grid.appendChild(
      el("div", { className: "song-info-item" }, [
        el("dt", { textContent: label }),
        el("dd", { textContent: value }),
      ])
    );
  }

  if (p.og_filename) {
    const ogCopyBtn = el("button", { className: "chip", type: "button", textContent: "Copy" });
    ogCopyBtn.addEventListener("click", () => copyText(p.og_filename, ogCopyBtn, "Copy"));
    grid.appendChild(
      el("div", { className: "song-info-item wide" }, [
        el("dt", { textContent: p.og_filename_label || "OG Filename" }),
        el("dd", {}, [
          el("div", { className: "og-box" }, [
            el("code", { textContent: p.og_filename }),
            ogCopyBtn,
          ]),
        ]),
      ])
    );
  }

  if (p.notes_body) {
    grid.appendChild(
      el("div", { className: "song-info-item wide" }, [
        el("dt", { textContent: "Tracker Notes" }),
        el("dd", {}, [el("div", { className: "notes-box", textContent: p.notes_body })]),
      ])
    );
  }

  panelWrap.appendChild(grid);

  // Secondary archive details collapsed by default
  const archiveFields = [];
  if (track.file_date) archiveFields.push(["File Date", track.file_date]);
  if (track.first_preview && track.first_preview !== "N/A") {
    archiveFields.push(["First Preview", track.first_preview]);
  }
  if (!isRel && track.og_file_leak_date && track.og_file_leak_date !== "N/A") {
    archiveFields.push(["OG File Leak Date", track.og_file_leak_date]);
  }
  if (track.download_source) {
    const srcMap = {
      pillows_get: "pillows.su (stream)",
      pillows_download: "pillows.su (raw)",
      imgur_gg: "imgur.gg",
      local_rip: "Local official rip",
      ytdlp: "SoundCloud / YouTube",
      ytdlp_yt_fallback: "YouTube Official Audio",
    };
    archiveFields.push(["Index Source", srcMap[track.download_source] || track.download_source]);
  }
  if (Array.isArray(p.file_properties)) {
    for (const prop of p.file_properties) {
      if (prop && prop.label && prop.value) {
        archiveFields.push([prop.label, prop.value]);
      }
    }
  }
  if (Array.isArray(p.file_date_properties)) {
    for (const prop of p.file_date_properties) {
      if (prop && prop.label && prop.value) {
        archiveFields.push([prop.label, prop.value]);
      }
    }
  }

  if (archiveFields.length > 0) {
    const archiveGrid = el("dl", { className: "song-info-grid" });
    for (const [label, value] of archiveFields) {
      archiveGrid.appendChild(
        el("div", { className: "song-info-item" }, [
          el("dt", { textContent: label }),
          el("dd", { textContent: value }),
        ])
      );
    }
    panelWrap.appendChild(
      el("details", { className: "archive-details" }, [
        el("summary", { textContent: "More archive details" }),
        archiveGrid,
      ])
    );
  }

  // Bidirectional Unreleased <-> Released cross-links
  const linkedReleases =
    Array.isArray(p.linked_releases) && p.linked_releases.length > 0
      ? p.linked_releases
      : p.linked_release
        ? [p.linked_release]
        : [];
  if (linkedReleases.length > 0) {
    const lrList = el("ul", { className: "related-tracks-list" });
    for (const lr of linkedReleases) {
      const lrSub = [
        formatCompactEra(lr),
        `Released #${lr.sheet_row}`,
        lr.track_type || null,
        String(lr.quality || "").toLowerCase() === "physical release"
          ? "Physical Release"
          : null,
      ].filter(Boolean);
      const lrBtn = el(
        "button",
        {
          type: "button",
          className: "related-track-btn",
          onClick: () =>
            openTrackerEntry("Released", lr.sheet_row, Number(lr.track_id || 0), {
              switchToSearch: mode !== "search",
            }),
        },
        [
          makeCoverElement(lr.cover_url, lr.era, "search-row-art", "search-row-mono", ""),
          el("div", { className: "related-track-copy" }, [
            el("span", { className: "related-track-title", textContent: lr.name }),
            el("span", { className: "related-track-sub", textContent: lrSub.join(" · ") }),
          ]),
          el("div", { className: "related-track-badges" }, [
            lr.exact_audio
              ? el("span", { className: "source-chip", textContent: "Same Audio" })
              : null,
            makeDbStatusChip(lr),
            el("span", { className: "pill released", textContent: "Open" }),
          ]),
        ]
      );
      lrList.appendChild(el("li", {}, [lrBtn]));
    }
    const lrHeading =
      linkedReleases.length === 1
        ? dbState === "linked_in_db"
          ? "Indexed via Released Track"
          : "Linked Released Track"
        : `Linked Released Tracks (${linkedReleases.length})`;
    panelWrap.appendChild(
      el("section", { className: "related-tracks-box" }, [
        el("div", { className: "related-tracks-head" }, [
          el("h3", { className: "section-title", textContent: lrHeading }),
        ]),
        lrList,
      ])
    );
  }

  if (Array.isArray(p.related_unreleased) && p.related_unreleased.length > 0) {
    const list = el("ul", { className: "related-tracks-list" });
    for (const u of p.related_unreleased) {
      const uSub = [
        u.era || "Unknown era",
        `#${u.sheet_row}`,
        u.track_type || null,
        u.available_length || null,
        u.quality && u.quality.toLowerCase() !== "not available" ? u.quality : null,
      ].filter(Boolean);
      const uBtn = el(
        "button",
        {
          type: "button",
          className: "related-track-btn",
          onClick: () =>
            openTrackerEntry("Unreleased", u.sheet_row, Number(u.track_id || 0), {
              switchToSearch: mode !== "search",
            }),
        },
        [
          makeCoverElement(u.cover_url, u.era, "search-row-art", "search-row-mono", ""),
          el("div", { className: "related-track-copy" }, [
            el("span", { className: "related-track-title", textContent: u.name }),
            el("span", { className: "related-track-sub", textContent: uSub.join(" · ") }),
          ]),
          el("div", { className: "related-track-badges" }, [
            u.exact_audio
              ? el("span", { className: "source-chip", textContent: "Audio Source" })
              : makeDbStatusChip(u),
            el("span", { className: "pill unreleased", textContent: "Unreleased" }),
          ]),
        ]
      );
      list.appendChild(el("li", {}, [uBtn]));
    }
    panelWrap.appendChild(
      el("section", { className: "related-tracks-box" }, [
        el("div", { className: "related-tracks-head" }, [
          el("h3", {
            className: "section-title",
            textContent: `Related Unreleased Versions (${p.related_unreleased.length})`,
          }),
        ]),
        list,
      ])
    );
  }

  card.appendChild(panelWrap);
  return card;
}

function renderIdentifyResult(restoreFocusSelector = null) {
  revokePreviewBlob();
  els.resultArea.replaceChildren();

  const res = state.activeMatchResponse;
  if (!res) {
    els.resultArea.hidden = true;
    return;
  }

  const limitNote = scanLimitNote(res, Number(res.query_duration_sec) || 0);
  if (limitNote) els.resultArea.appendChild(limitNote);

  const rawCandidates =
    Array.isArray(res.candidates) && res.candidates.length > 0
      ? res.candidates
      : res.best
        ? [res.best]
        : [];

  // Filter out low-confidence noise rows (e.g. 0.5% random hash collisions)
  const candidates = res.matched
    ? rawCandidates.filter(
        (c, i) => i === 0 || Boolean(c.is_confident) || (Number(c.accuracy_pct) || 0) >= 10
      )
    : rawCandidates.filter((c) => (Number(c.accuracy_pct) || 0) >= 5).slice(0, 5);

  if (candidates.length === 0) {
    els.resultArea.appendChild(
      el("div", {
        className: "notice warn",
        textContent:
          "No matching track found in the index. Try a longer or clearer segment, pick a different Start at timestamp, or make sure Speed search and Pitch search are enabled.",
      })
    );
    els.resultArea.hidden = false;
    announce("No matching track found.");
    return;
  }

  const idx = Math.max(0, Math.min(state.selectedCandidateIdx, candidates.length - 1));
  state.selectedCandidateIdx = idx;
  const active = candidates[idx];

  const card = renderTrackCard(active, {
    mode: "identify",
    isMatched: Boolean(res.matched),
    responseMeta: {
      speed_factor: res.speed_factor,
      pitch_semitones: res.pitch_semitones,
      clip_offset_sec: res.clip_offset_sec,
      elapsed_ms: res.elapsed_ms,
    },
    candidates,
    selectedCandidateIdx: idx,
    onSelectCandidate: (newIdx, focusSel) => {
      state.selectedCandidateIdx = newIdx;
      renderIdentifyResult(focusSel);
      const chosen = candidates[newIdx];
      announce(`Showing candidate ${newIdx + 1}: ${chosen?.parsed?.title || chosen?.name || "track"}`);
    },
    onSelectClip: (clipTrackId, focusSel) => loadSpecificClipIntoIdentify(active, clipTrackId, focusSel),
  });
  els.resultArea.appendChild(card);
  els.resultArea.hidden = false;

  if (restoreFocusSelector) {
    const target = els.resultArea.querySelector(restoreFocusSelector);
    if (target instanceof HTMLElement) target.focus({ preventScroll: true });
  }
}

async function loadSpecificClipIntoIdentify(active, clipTrackId, restoreFocusSelector = null) {
  const seq = ++state.clipSeq;
  const before = state.activeMatchResponse;
  const matchedId = active.matched_track_id || active.track_id;
  try {
    const res = await fetch(`./api/tracks/${encodeURIComponent(clipTrackId)}`, {
      headers: apiHeaders(),
    });
    if (res.status === 401) {
      handleUnauthorized();
      return;
    }
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const detail = await res.json();
    const cur = state.activeMatchResponse;
    if (!cur || cur !== before || seq !== state.clipSeq) return;
    const cands = cur.candidates?.length ? [...cur.candidates] : [cur.best];
    const idx = cands.findIndex((c) => (c?.matched_track_id || c?.track_id) === matchedId);
    if (idx >= 0) {
      cands[idx] = {
        ...active,
        ...detail,
        matched_track_id: matchedId,
        aligned_hits: active.aligned_hits,
        exact_hits: active.exact_hits,
        total_hits: active.total_hits,
        match_time_sec: active.match_time_sec,
        accuracy_pct: active.accuracy_pct,
        confidence: active.confidence,
        is_confident: active.is_confident,
      };
      // A copy, because the session history holds the original result.
      state.activeMatchResponse = { ...cur, candidates: cands };
      renderIdentifyResult(restoreFocusSelector);
    }
  } catch {
    showToast("Could not load selected clip details", "err");
  }
}

const TIMELINE_PALETTE = [
  { rgb: [155, 48, 214], accent: "#b565e0", tint: "#d6a3f2" }, // Purple
  { rgb: [59, 130, 246], accent: "#60a5fa", tint: "#93c5fd" }, // Steel Blue
  { rgb: [29, 185, 84], accent: "#3ecf72", tint: "#5ae68e" }, // Emerald
  { rgb: [212, 160, 23], accent: "#e5b835", tint: "#f5cc3b" }, // Amber
  { rgb: [225, 68, 106], accent: "#f06587", tint: "#fda4ba" }, // Rose Crimson
  { rgb: [20, 168, 184], accent: "#38c5d4", tint: "#7de2ed" }, // Cyan Teal
  { rgb: [108, 99, 240], accent: "#8a82f8", tint: "#b8b3ff" }, // Indigo
  { rgb: [224, 112, 48], accent: "#eb8952", tint: "#f7b48b" }, // Warm Orange
];

function timelineSongKey(seg) {
  const m = seg?.match || {};
  return (
    m.group_key ||
    m.source_key ||
    `${m.sheet_tab || "Unreleased"}:${m.sheet_row || 0}:${String(m.parsed?.title || m.name || "").toLowerCase()}`
  );
}

function assignTimelineColors(segs) {
  const keyToPal = new Map();
  let nextIdx = 0;
  let prevIdx = -1;
  return segs.map((seg) => {
    const key = timelineSongKey(seg);
    if (keyToPal.has(key)) {
      const idx = keyToPal.get(key);
      prevIdx = idx;
      return TIMELINE_PALETTE[idx];
    }
    let idx = nextIdx % TIMELINE_PALETTE.length;
    if (idx === prevIdx && TIMELINE_PALETTE.length > 1) {
      idx = (idx + 1) % TIMELINE_PALETTE.length;
    }
    nextIdx += 1;
    prevIdx = idx;
    keyToPal.set(key, idx);
    return TIMELINE_PALETTE[idx];
  });
}

function mixRgbTriplet(rgbs) {
  if (!rgbs.length) return [155, 48, 214];
  let r = 0;
  let g = 0;
  let b = 0;
  for (const c of rgbs) {
    r += c[0];
    g += c[1];
    b += c[2];
  }
  const n = rgbs.length;
  return [Math.round(r / n), Math.round(g / n), Math.round(b / n)];
}

function computeTimelineOverlaps(segs, colors) {
  if (segs.length < 2) return [];
  const rawBounds = [];
  for (const seg of segs) {
    const s = Math.max(0, Number(seg.start_sec) || 0);
    const e = Math.max(s, Number(seg.end_sec) || s);
    rawBounds.push(s, e);
  }
  rawBounds.sort((a, b) => a - b);
  const bounds = [];
  for (const t of rawBounds) {
    if (!bounds.length || t - bounds[bounds.length - 1] > 1e-4) bounds.push(t);
  }

  const slices = [];
  for (let i = 0; i < bounds.length - 1; i += 1) {
    const t0 = bounds[i];
    const t1 = bounds[i + 1];
    if (t1 - t0 <= 0.05) continue;
    const covering = [];
    for (let j = 0; j < segs.length; j += 1) {
      const s = Number(segs[j].start_sec) || 0;
      const e = Number(segs[j].end_sec) || 0;
      if (s <= t0 + 1e-4 && e >= t1 - 1e-4) covering.push(j);
    }
    if (covering.length < 2) continue;
    covering.sort(
      (a, b) =>
        (Number(segs[a].start_sec) || 0) - (Number(segs[b].start_sec) || 0) ||
        a - b
    );
    const sig = covering.join(",");
    const prev = slices[slices.length - 1];
    if (prev && prev.sig === sig && Math.abs(prev.end_sec - t0) <= 1e-3) {
      prev.end_sec = t1;
    } else {
      slices.push({
        start_sec: t0,
        end_sec: t1,
        sig,
        indices: covering,
        colors: covering.map((j) => colors[j]),
        titles: covering.map((j) => segs[j].match?.parsed?.title || segs[j].match?.name || "Unknown"),
      });
    }
  }
  return slices;
}

function renderTimelineResult(restoreFocusSelector = null) {
  revokePreviewBlob();
  els.resultArea.replaceChildren();

  const tl = state.activeTimelineResponse;
  if (!tl) {
    els.resultArea.hidden = true;
    return;
  }

  const limitNote = scanLimitNote(tl, Number(tl.duration_sec) || 0);
  if (limitNote) els.resultArea.appendChild(limitNote);

  const segs = Array.isArray(tl.segments) ? tl.segments : [];
  if (segs.length === 0) {
    els.resultArea.appendChild(
      el("div", {
        className: "notice warn",
        textContent: `Scanned ${fmtMmss(tl.duration_sec)} in ${Math.round(Number(tl.elapsed_ms) || 0)} ms — no confident song segments were detected.`,
      })
    );
    els.resultArea.hidden = false;
    announce("No confident song segments detected in timeline.");
    return;
  }

  const startOffset = Math.max(0, Number(tl.start_sec) || 0);
  const totalDur = Math.max(
    1,
    startOffset + (Number(tl.duration_sec) || 0),
    segs[segs.length - 1].end_sec || 1
  );
  const idx = Math.max(0, Math.min(state.selectedSegmentIdx, segs.length - 1));
  state.selectedSegmentIdx = idx;

  const segColors = assignTimelineColors(segs);
  const uniqueSongCount = new Set(segs.map(timelineSongKey)).size;
  const overlaps = computeTimelineOverlaps(segs, segColors);

  const bar = el("div", { className: "timeline-bar", role: "group", "aria-label": "Detected timeline segments" });
  const list = el("ul", { className: "timeline-list" });

  segs.forEach((seg, i) => {
    const leftPct = Math.max(0, Math.min(100, (seg.start_sec / totalDur) * 100));
    const widthPct = Math.max(2, Math.min(100 - leftPct, ((seg.end_sec - seg.start_sec) / totalDur) * 100));
    const m = seg.match || {};
    const title = m.parsed?.title || m.name || "Unknown";
    const startTxt = fmtMmss(seg.start_sec);
    const endTxt = fmtMmss(seg.end_sec);
    const rangeLabel = `${title}, ${startTxt} to ${endTxt}`;
    const pal = segColors[i];
    const rgbStr = pal.rgb.join(",");

    const selectSeg = (focusSel) => {
      state.selectedSegmentIdx = i;
      const activeMedia = getActiveNativeMedia();
      if (activeMedia) {
        activeMedia.currentTime = Math.max(0, Number(seg.start_sec) || 0);
      }
      renderTimelineResult(focusSel);
      announce(`Showing segment ${i + 1}: ${rangeLabel}`);
    };

    const segDur = Math.max(0.01, seg.end_sec - seg.start_sec);
    let leftOvSec = 0;
    let rightOvSec = 0;
    for (const ov of overlaps) {
      if (ov.start_sec <= seg.start_sec + 0.05 && ov.end_sec > seg.start_sec) {
        leftOvSec = Math.max(leftOvSec, Math.min(seg.end_sec, ov.end_sec) - seg.start_sec);
      }
      if (ov.end_sec >= seg.end_sec - 0.05 && ov.start_sec < seg.end_sec) {
        rightOvSec = Math.max(rightOvSec, seg.end_sec - Math.max(seg.start_sec, ov.start_sec));
      }
    }
    const unoccludedSec = Math.max(0, segDur - leftOvSec - rightOvSec);
    const unoccludedPct = (unoccludedSec / totalDur) * 100;
    const padLeftPct = Math.min(48, (leftOvSec / segDur) * 100);
    const padRightPct = Math.min(48, (rightOvSec / segDur) * 100);
    const segChildren = unoccludedPct >= 9.5 ? [el("span", { className: "timeline-seg-label", textContent: title })] : [];
    bar.appendChild(
      el(
        "button",
        {
          type: "button",
          tabindex: widthPct < 4 ? "-1" : undefined,
          className: `timeline-seg-block${i === idx ? " on" : ""}`,
          style: `left:calc(${leftPct}% + 2px);width:max(6px, calc(${widthPct}% - 4px));--seg-rgb:${rgbStr};--seg-accent:${pal.accent};--seg-tint:${pal.tint};--seg-pad-l:calc(${padLeftPct.toFixed(1)}% + 8px);--seg-pad-r:calc(${padRightPct.toFixed(1)}% + 8px)`,
          title: `${startTxt} – ${endTxt}: ${title}`,
          "aria-label": rangeLabel,
          "aria-pressed": String(i === idx),
          onClick: () => selectSeg(".timeline-item-btn.on"),
        },
        segChildren
      )
    );

    list.appendChild(
      el("li", {}, [
        el(
          "button",
          {
            type: "button",
            className: `timeline-item-btn${i === idx ? " on" : ""}`,
            style: `--seg-rgb:${rgbStr};--seg-accent:${pal.accent};--seg-tint:${pal.tint}`,
            "aria-current": i === idx ? "true" : undefined,
            onClick: () => selectSeg(".timeline-item-btn.on"),
          },
          [
            el("span", { className: "timeline-dot", "aria-hidden": "true" }),
            el("span", { className: "timeline-ts", textContent: `${startTxt} – ${endTxt}` }),
            el("div", { className: "timeline-copy" }, [
              el("strong", { textContent: title }),
              el("span", {
                textContent: `${m.era || "?"} · ${m.sheet_tab || "Unreleased"} · ${fmtPct(m.accuracy_pct)}`,
              }),
            ]),
          ]
        ),
      ])
    );
  });

  overlaps.forEach((ov) => {
    const ovLeft = Math.max(0, Math.min(100, (ov.start_sec / totalDur) * 100));
    const ovWidth = Math.max(0.8, Math.min(100 - ovLeft, ((ov.end_sec - ov.start_sec) / totalDur) * 100));
    const allRgbs = ov.colors.map((c) => c.rgb);
    const mix = mixRgbTriplet(allRgbs);
    let ovBg;
    if (allRgbs.length === 2) {
      const a = allRgbs[0];
      const b = allRgbs[1];
      ovBg = `linear-gradient(90deg, rgba(${a.join(",")}, 0.30) 0%, rgba(${mix.join(",")}, 0.48) 50%, rgba(${b.join(",")}, 0.30) 100%)`;
    } else {
      ovBg = `linear-gradient(90deg, rgba(${mix.join(",")}, 0.42), rgba(${mix.join(",")}, 0.42))`;
    }
    bar.appendChild(
      el("div", {
        className: "timeline-overlap-band",
        "aria-hidden": "true",
        style: `left:calc(${ovLeft}% + 1px);width:max(4px, calc(${ovWidth}% - 2px));--ov-bg:${ovBg};--ov-mix-rgb:${mix.join(",")}`,
        title: `Overlap: ${ov.titles.join(" + ")} (${fmtMmss(ov.start_sec)} – ${fmtMmss(ov.end_sec)})`,
      })
    );
  });

  const tickCount = totalDur < 20 ? 3 : 5;
  const ruler = el("div", { className: "timeline-ruler", "aria-hidden": "true" });
  for (let t = 0; t < tickCount; t += 1) {
    const sec = t === tickCount - 1 ? totalDur : (totalDur * t) / (tickCount - 1);
    ruler.appendChild(el("span", { textContent: fmtMmss(sec) }));
  }

  const headText =
    uniqueSongCount < segs.length
      ? `Timeline · ${segs.length} segments (${uniqueSongCount} song${uniqueSongCount === 1 ? "" : "s"})${startOffset > 0 ? ` from ${fmtMmss(startOffset)}` : ""} in ${fmtMmss(totalDur)}`
      : `Timeline · ${segs.length} song${segs.length === 1 ? "" : "s"} found${startOffset > 0 ? ` from ${fmtMmss(startOffset)}` : ""} in ${fmtMmss(totalDur)}`;

  const trackWrap = el("div", { className: "timeline-track" }, [bar, ruler]);

  const overview = el("div", { className: "panel", style: "margin-top:16px" }, [
    el("div", { className: "match-switcher-head" }, [
      el("span", {
        className: "match-switcher-label",
        textContent: headText,
      }),
      el("span", { className: "muted", textContent: `${Math.round(Number(tl.elapsed_ms) || 0)} ms` }),
    ]),
    trackWrap,
    list,
  ]);
  els.resultArea.appendChild(overview);

  const activeSeg = segs[idx];
  const card = renderTrackCard(activeSeg.match, {
    mode: "timeline",
    isMatched: true,
    responseMeta: {
      speed_factor: activeSeg.speed_factor,
      pitch_semitones: activeSeg.pitch_semitones,
      clip_offset_sec: 0,
      elapsed_ms: tl.elapsed_ms,
    },
    headerExtra: el("p", {
      className: "muted",
      style: "margin-bottom:10px",
      textContent: `Detected in uploaded recording at ${fmtMmss(activeSeg.start_sec)} – ${fmtMmss(activeSeg.end_sec)}`,
    }),
  });
  els.resultArea.appendChild(card);
  els.resultArea.hidden = false;

  if (restoreFocusSelector) {
    const target = els.resultArea.querySelector(restoreFocusSelector);
    if (target instanceof HTMLElement) target.focus({ preventScroll: true });
  }
}

function pushHistory(label, type, payload) {
  let summary = "No match";
  if (type === "timeline") {
    const n = payload.segments?.length || 0;
    summary = `Timeline: ${n} segment${n === 1 ? "" : "s"}`;
  } else if (payload.matched && payload.best) {
    summary = `${payload.best.parsed?.title || payload.best.name} (${fmtPct(payload.best.accuracy_pct)})`;
  } else if (payload.candidates?.length) {
    summary = `Low conf: ${payload.candidates[0].parsed?.title || payload.candidates[0].name}`;
  }

  state.history.unshift({
    label,
    type,
    sourceKind: state.lastMode,
    sourceUrl: state.lastMode === "url" ? state.lastUrl : "",
    sourceFile: state.lastMode === "file" ? state.lastFile : null,
    scanOpts: state.lastScanOpts,
    embedInfo: state.lastMode === "url" ? state.lastEmbedInfo : null,
    payload,
    summary,
  });
  if (state.history.length > 12) state.history.pop();
  state.activeHistoryIdx = 0;
  renderHistory();
}

function renderHistory() {
  if (!state.history.length) {
    els.historyWrap.hidden = true;
    return;
  }
  els.historyCount.textContent = String(state.history.length);
  els.historyList.replaceChildren();
  state.history.forEach((item, idx) => {
    els.historyList.appendChild(
      el("li", {}, [
        el(
          "button",
          {
            className: "history-item",
            type: "button",
            "aria-current": idx === state.activeHistoryIdx ? "true" : undefined,
            onClick: () => {
              cancelActiveScan(false);
              state.activeHistoryIdx = idx;
              els.identifyError.hidden = true;
              if (item.sourceKind === "url") {
                revokeLocalAudio();
                state.lastMode = "url";
                state.lastUrl = item.sourceUrl || item.label || "";
                state.lastFile = null;
                if (item.embedInfo) {
                  renderUrlEmbed(item.embedInfo, null);
                } else if (state.lastUrl) {
                  loadUrlEmbed(state.lastUrl, 0, null);
                }
              } else if (item.sourceFile) {
                showFileClip(item.sourceFile, item.label, fmtBytes(item.sourceFile.size));
              }
              els.clipBar.hidden = false;
              state.lastScanOpts = item.scanOpts;
              syncRescanVisibility();
              if (item.type === "timeline") {
                state.activeMatchResponse = null;
                state.activeTimelineResponse = item.payload;
                state.selectedSegmentIdx = 0;
                renderTimelineResult();
              } else {
                state.activeTimelineResponse = null;
                state.activeMatchResponse = item.payload;
                state.selectedCandidateIdx = 0;
                renderIdentifyResult();
              }
              renderHistory();
              announce(`Restored ${item.label}: ${item.summary}`);
            },
          },
          [
            el("span", { className: "history-item-query", textContent: item.label }),
            el("span", { className: "history-item-result", textContent: item.summary }),
          ]
        ),
      ])
    );
  });
  els.historyWrap.hidden = false;
}

function encodeWavBlob(chunks, totalSamples, sampleRate) {
  const safeRate = Math.max(8000, Math.round(Number(sampleRate) || 48000));
  const dataBytes = totalSamples * 2;
  const buf = new ArrayBuffer(44 + dataBytes);
  const view = new DataView(buf);
  const writeStr = (offset, str) => {
    for (let i = 0; i < str.length; i += 1) {
      view.setUint8(offset + i, str.charCodeAt(i));
    }
  };
  writeStr(0, "RIFF");
  view.setUint32(4, 36 + dataBytes, true);
  writeStr(8, "WAVE");
  writeStr(12, "fmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, safeRate, true);
  view.setUint32(28, safeRate * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  writeStr(36, "data");
  view.setUint32(40, dataBytes, true);
  let offset = 44;
  for (const chunk of chunks) {
    for (let i = 0; i < chunk.length && offset + 2 <= buf.byteLength; i += 1) {
      const s = Math.max(-1, Math.min(1, chunk[i]));
      view.setInt16(offset, s < 0 ? s * 0x8000 : s * 0x7fff, true);
      offset += 2;
    }
  }
  return new Blob([buf], { type: "audio/wav" });
}

async function refreshMicDeviceList() {
  if (!els.micDeviceSelect || !navigator.mediaDevices?.enumerateDevices) return;
  try {
    const devices = await navigator.mediaDevices.enumerateDevices();
    const inputs = devices.filter((d) => d.kind === "audioinput" && d.deviceId);
    if (inputs.length < 2) {
      els.micDeviceSelect.hidden = true;
      els.micDeviceSelect.replaceChildren();
      return;
    }
    const prev = state.mic.deviceId;
    els.micDeviceSelect.replaceChildren();
    inputs.forEach((dev, i) => {
      const opt = el("option", {
        value: dev.deviceId,
        textContent: dev.label || `Microphone ${i + 1}`,
      });
      if (dev.deviceId === prev) opt.selected = true;
      els.micDeviceSelect.appendChild(opt);
    });
    if (!prev || !inputs.some((d) => d.deviceId === prev)) {
      const activeTrack = state.mic.stream?.getAudioTracks?.()[0];
      const activeId = activeTrack?.getSettings?.().deviceId || "";
      if (activeId && inputs.some((d) => d.deviceId === activeId)) {
        els.micDeviceSelect.value = activeId;
        state.mic.deviceId = activeId;
      } else {
        els.micDeviceSelect.selectedIndex = 0;
        state.mic.deviceId = inputs[0].deviceId;
      }
    }
    els.micDeviceSelect.hidden = false;
  } catch {
    els.micDeviceSelect.hidden = true;
  }
}

function cleanupMicHardware() {
  const m = state.mic;
  clearInterval(m.tickTimer);
  for (const node of [m.source, m.analyser, m.captureNode, m.zeroGain]) {
    if (!node) continue;
    try {
      if ("onaudioprocess" in node) node.onaudioprocess = null;
      if (node.port) node.port.onmessage = null;
      node.disconnect();
    } catch {
      /* ignore */
    }
  }
  m.source = null;
  m.analyser = null;
  m.captureNode = null;
  m.zeroGain = null;
  if (m.stream) {
    try {
      m.stream.getTracks().forEach((t) => t.stop());
    } catch {
      /* ignore */
    }
    m.stream = null;
  }
  if (m.ctx) {
    const oldCtx = m.ctx;
    m.ctx = null;
    oldCtx.close().catch(() => {});
  }
  if (els.micCard) els.micCard.style.setProperty("--mic-level", "0");
  if (els.micMeterFill) els.micMeterFill.style.width = "4%";
}

function setMicUiIdle() {
  if (!els.micCard) return;
  els.micCard.classList.remove("listening");
  els.micCard.style.setProperty("--mic-level", "0");
  els.micBtn.setAttribute("aria-pressed", "false");
  els.micBtn.disabled = false;
  els.micTitle.textContent = "Listen with Mic";
  els.micSub.textContent = "Identify playing audio like Shazam";
  els.micLiveControls.hidden = true;
  els.micMeterFill.style.width = "4%";
  els.micTimer.textContent = `0:00 / ${fmtMmss(MIC_MAX_SECONDS)}`;
  els.micHint.textContent = "";
  els.micHint.hidden = true;
}

function setMicUiListening(title = "Listening...", sub = "Click to stop & identify") {
  if (!els.micCard) return;
  els.micCard.classList.add("listening");
  els.micBtn.setAttribute("aria-pressed", "true");
  els.micBtn.disabled = false;
  els.micTitle.textContent = title;
  els.micSub.textContent = sub;
  els.micLiveControls.hidden = false;
  els.micHint.hidden = true;
  els.micHint.textContent = "";
}

function snapshotMicWavFile() {
  const m = state.mic;
  const blob = encodeWavBlob(m.chunks, m.totalSamples, m.sampleRate);
  return new File([blob], "mic-recording.wav", { type: "audio/wav" });
}

async function sendMicIdentifyProbe(wavFile, { allowHeavy = false, signal = undefined } = {}) {
  const form = new FormData();
  form.append("file", wavFile, wavFile.name);
  form.append("top_k", "8");
  form.append("timeline", "false");
  form.append("speed_search", allowHeavy ? String(Boolean(els.optSpeed.checked)) : "false");
  form.append("pitch_search", allowHeavy ? String(Boolean(els.optPitch.checked)) : "false");
  try {
    const res = await fetch("./identify", {
      method: "POST",
      headers: apiHeaders(),
      body: form,
      signal,
    });
    if (!res.ok) {
      let detail = `Server returned HTTP ${res.status}`;
      try {
        const err = await res.json();
        if (err?.detail) detail = err.detail;
      } catch {
        /* ignore */
      }
      return { ok: false, status: res.status, data: null, detail };
    }
    const data = await res.json();
    return { ok: true, status: res.status, data, detail: "" };
  } catch (err) {
    if (err?.name === "AbortError") {
      return { ok: false, status: 0, data: null, detail: "", aborted: true };
    }
    return { ok: false, status: 0, data: null, detail: err?.message || "Network error while identifying." };
  }
}

function showMicClip(wavFile, durLabel) {
  showFileClip(wavFile, "Mic recording", `${fmtBytes(wavFile.size)} · ${durLabel} captured`);
  state.lastScanOpts = {
    timeline: false,
    speed: Boolean(els.optSpeed.checked),
    pitch: Boolean(els.optPitch.checked),
    startSec: 0,
  };
  syncRescanVisibility();
}

function applyMicResult(data, wavFile, elapsedSec, { isFinal = false } = {}) {
  const durLabel = fmtMmss(Math.max(1, elapsedSec));
  if (state.lastFile !== wavFile) showMicClip(wavFile, durLabel);

  state.activeTimelineResponse = null;
  state.activeMatchResponse = data;
  state.selectedCandidateIdx = 0;
  renderIdentifyResult();
  pushHistory(`Mic (${durLabel})`, "identify", data);

  if (data.matched && data.best) {
    const title = data.best.parsed?.title || data.best.name || "track";
    showToast(`Match found: ${title}`, "ok");
    announce(`Matched ${title}, ${fmtPct(data.best.accuracy_pct)} confidence.`);
  } else if (isFinal) {
    const warnEl = els.resultArea.querySelector(".notice.warn");
    if (warnEl) {
      warnEl.textContent =
        "No matching track found from the mic recording. Move closer to the speaker, turn up the volume, switch mic input if needed, or try again.";
    }
    announce("No matching track found from microphone audio.");
  }
}

async function startMicListening() {
  if (state.mic.starting || state.mic.active || state.mic.finalizing) return;
  if (els.emptyDbBanner && !els.emptyDbBanner.hidden) {
    showToast("Load a fingerprint database in the Database tab first", "err");
    return;
  }
  if (!navigator.mediaDevices || typeof navigator.mediaDevices.getUserMedia !== "function") {
    renderIdentifyError(
      "Microphone access requires localhost (127.0.0.1 / localhost) or HTTPS in your browser."
    );
    return;
  }

  if (!els.localAudio.paused) els.localAudio.pause();
  if (!els.localVideo.paused) els.localVideo.pause();
  if (state.activePreviewAudio && !state.activePreviewAudio.paused) {
    state.activePreviewAudio.pause();
  }
  cancelActiveScan(false);
  clearUrlHint();
  els.identifyError.hidden = true;
  els.resultArea.hidden = true;
  state.activeMatchResponse = null;
  state.activeTimelineResponse = null;

  const sessionId = ++state.mic.sessionId;
  const buildConstraints = (deviceId) => ({
    audio: {
      echoCancellation: false,
      noiseSuppression: false,
      autoGainControl: false,
      channelCount: { ideal: 1 },
      ...(deviceId ? { deviceId: { exact: deviceId } } : {}),
    },
  });

  state.mic.starting = true;
  setMicUiListening("Requesting mic...", "Allow microphone access in your browser");
  let stream;
  try {
    try {
      stream = await navigator.mediaDevices.getUserMedia(buildConstraints(state.mic.deviceId));
    } catch (err) {
      if (state.mic.deviceId && (err?.name === "OverconstrainedError" || err?.name === "NotFoundError")) {
        state.mic.deviceId = "";
        stream = await navigator.mediaDevices.getUserMedia(buildConstraints(""));
      } else {
        throw err;
      }
    }
  } catch (err) {
    if (state.mic.sessionId !== sessionId) return;
    state.mic.starting = false;
    setMicUiIdle();
    const errName = String(err?.name || "");
    if (errName === "NotAllowedError" || errName === "PermissionDeniedError") {
      renderIdentifyError("Microphone permission denied by browser.");
    } else if (errName === "NotFoundError" || errName === "DevicesNotFoundError") {
      renderIdentifyError("No microphone input device found.");
    } else if (errName === "NotReadableError" || errName === "TrackStartError") {
      renderIdentifyError("Microphone is in use by another app or could not be opened.");
    } else {
      renderIdentifyError(err?.message || "Could not start microphone capture.");
    }
    return;
  }

  if (state.mic.sessionId !== sessionId) {
    stream.getTracks().forEach((t) => t.stop());
    return;
  }

  const AudioCtx = window.AudioContext || window.webkitAudioContext;
  if (!AudioCtx) {
    stream.getTracks().forEach((t) => t.stop());
    state.mic.starting = false;
    setMicUiIdle();
    renderIdentifyError("Your browser does not support Web Audio microphone capture.");
    return;
  }

  let ctx;
  try {
    ctx = new AudioCtx();
    if (ctx.state === "suspended") {
      await ctx.resume().catch(() => {});
    }
    if (state.mic.sessionId !== sessionId) {
      stream.getTracks().forEach((t) => t.stop());
      ctx.close().catch(() => {});
      return;
    }
    const source = ctx.createMediaStreamSource(stream);
    const analyser = ctx.createAnalyser();
    analyser.fftSize = 1024;
    const zeroGain = ctx.createGain();
    zeroGain.gain.value = 0;

    state.mic.stream = stream;
    state.mic.ctx = ctx;
    state.mic.source = source;
    state.mic.analyser = analyser;
    state.mic.zeroGain = zeroGain;
    state.mic.chunks = [];
    state.mic.totalSamples = 0;
    state.mic.sampleRate = ctx.sampleRate || 48000;
    state.mic.startedAt = performance.now();
    state.mic.probeIdx = 0;
    state.mic.probeInFlight = false;
    state.mic.probeAbort = null;
    state.mic.peakRms = 0;
    state.mic.starting = false;
    state.mic.active = true;

    const pushChunk = (samples) => {
      if (!state.mic.active || state.mic.sessionId !== sessionId) return;
      state.mic.chunks.push(samples);
      state.mic.totalSamples += samples.length;
    };

    let captureNode = null;
    if (ctx.audioWorklet && typeof AudioWorkletNode !== "undefined") {
      let workletUrl = "";
      try {
        workletUrl = URL.createObjectURL(
          new Blob([MIC_WORKLET_CODE], { type: "application/javascript" })
        );
        await ctx.audioWorklet.addModule(workletUrl);
        if (state.mic.sessionId !== sessionId) return;
        const workletNode = new AudioWorkletNode(ctx, "yeat-mic-capture", {
          numberOfInputs: 1,
          numberOfOutputs: 1,
          outputChannelCount: [1],
        });
        workletNode.port.onmessage = (ev) => {
          if (ev.data && ev.data.length) pushChunk(ev.data);
        };
        captureNode = workletNode;
      } catch {
        captureNode = null;
      } finally {
        if (workletUrl) URL.revokeObjectURL(workletUrl);
      }
    }

    if (state.mic.sessionId !== sessionId) return;
    if (!captureNode) {
      const proc = ctx.createScriptProcessor(4096, 1, 1);
      proc.onaudioprocess = (ev) => {
        const ch = ev.inputBuffer?.getChannelData?.(0);
        if (ch && ch.length) pushChunk(new Float32Array(ch));
      };
      captureNode = proc;
    }

    state.mic.captureNode = captureNode;
    source.connect(analyser);
    source.connect(captureNode);
    captureNode.connect(zeroGain);
    zeroGain.connect(ctx.destination);
  } catch (err) {
    cleanupMicHardware();
    stream.getTracks().forEach((t) => t.stop());
    state.mic.starting = false;
    state.mic.active = false;
    state.mic.chunks = [];
    state.mic.totalSamples = 0;
    setMicUiIdle();
    renderIdentifyError(err?.message || "Could not initialize microphone audio pipeline.");
    return;
  }

  setMicUiListening("Listening...", "Click to stop & identify");
  refreshMicDeviceList();
  announce("Listening with microphone.");

  const hasFloat = typeof state.mic.analyser?.getFloatTimeDomainData === "function";
  const timeBuf = hasFloat
    ? new Float32Array(state.mic.analyser.fftSize)
    : new Uint8Array(state.mic.analyser.fftSize);

  const runProbe = async (elapsedAtProbe) => {
    if (!state.mic.active || state.mic.sessionId !== sessionId || state.mic.probeInFlight) return;
    if (state.mic.totalSamples < Math.floor(state.mic.sampleRate * 1.5)) return;
    const wavFile = snapshotMicWavFile();
    const controller = new AbortController();
    state.mic.probeAbort = controller;
    state.mic.probeInFlight = true;
    els.micSub.textContent = "Checking for match...";
    const allowHeavy = elapsedAtProbe >= 10.5;
    const res = await sendMicIdentifyProbe(wavFile, { allowHeavy, signal: controller.signal });
    if (state.mic.sessionId !== sessionId) return;
    state.mic.probeInFlight = false;
    state.mic.probeAbort = null;
    if (!state.mic.active || res.aborted) return;
    if (res.status === 401) {
      stopMicListening({ cancel: true, silent: true });
      handleUnauthorized();
      renderIdentifyError("API key required to identify tracks.", 401);
      return;
    }
    if (res.ok && res.data?.matched) {
      cleanupMicHardware();
      state.mic.active = false;
      state.mic.chunks = [];
      state.mic.totalSamples = 0;
      setMicUiIdle();
      applyMicResult(res.data, wavFile, elapsedAtProbe, { isFinal: false });
      return;
    }
    if (state.mic.active) {
      els.micSub.textContent = "Still listening... click to stop";
    }
  };

  const tick = () => {
    if (!state.mic.active || state.mic.sessionId !== sessionId) return;
    const elapsed = (performance.now() - state.mic.startedAt) / 1000;

    if (state.mic.analyser) {
      let sumSq = 0;
      if (hasFloat) {
        state.mic.analyser.getFloatTimeDomainData(timeBuf);
        for (let i = 0; i < timeBuf.length; i += 1) sumSq += timeBuf[i] * timeBuf[i];
      } else {
        state.mic.analyser.getByteTimeDomainData(timeBuf);
        for (let i = 0; i < timeBuf.length; i += 1) {
          const v = (timeBuf[i] - 128) / 128;
          sumSq += v * v;
        }
      }
      const rms = Math.sqrt(sumSq / timeBuf.length);
      if (rms > state.mic.peakRms) state.mic.peakRms = rms;
      const level = Math.min(1, rms * 5.2);
      els.micCard.style.setProperty("--mic-level", level.toFixed(3));
      els.micMeterFill.style.width = `${Math.max(4, Math.min(100, Math.round(level * 100)))}%`;
    }

    els.micTimer.textContent = `${fmtMmss(Math.min(elapsed, MIC_MAX_SECONDS))} / ${fmtMmss(MIC_MAX_SECONDS)}`;

    if (elapsed >= 2.5 && state.mic.peakRms < MIC_QUIET_THRESHOLD) {
      els.micHint.textContent = "Audio is very quiet — turn up the speaker or switch mic input.";
      els.micHint.hidden = false;
    } else if (state.mic.peakRms >= MIC_QUIET_THRESHOLD && !els.micHint.hidden) {
      els.micHint.hidden = true;
    }

    if (
      state.mic.probeIdx < MIC_PROBE_SCHEDULE_SEC.length &&
      elapsed >= MIC_PROBE_SCHEDULE_SEC[state.mic.probeIdx] &&
      !state.mic.probeInFlight
    ) {
      state.mic.probeIdx += 1;
      runProbe(elapsed);
    }

    if (elapsed >= MIC_MAX_SECONDS) {
      stopMicListening({ cancel: false });
      return;
    }
  };
  // Not requestAnimationFrame: that stops in a background tab, and so would the 15 s limit.
  state.mic.tickTimer = setInterval(tick, 33);
}

async function stopMicListening({ cancel = false, silent = false } = {}) {
  const m = state.mic;
  if (!m.starting && !m.active && !m.finalizing) return;

  if (m.probeAbort) {
    try {
      m.probeAbort.abort();
    } catch {
      /* ignore */
    }
    m.probeAbort = null;
  }
  m.probeInFlight = false;

  if (cancel) {
    m.sessionId += 1;
    const wasFinalizing = m.finalizing;
    m.finalizing = false;
    m.starting = false;
    m.active = false;
    cleanupMicHardware();
    m.chunks = [];
    m.totalSamples = 0;
    if (wasFinalizing && state.identifyAbort) {
      const ctrl = state.identifyAbort;
      state.identifyAbort = null;
      ctrl.abort();
    }
    setScanning(false);
    setMicUiIdle();
    if (!silent) {
      showToast("Mic listening cancelled");
      announce("Microphone listening cancelled.");
    }
    return;
  }

  if (!m.active) return;
  const elapsed = Math.max(0, (performance.now() - m.startedAt) / 1000);
  const hadSamples = m.totalSamples > 0;
  const wavFile = hadSamples ? snapshotMicWavFile() : null;
  m.active = false;
  cleanupMicHardware();
  m.chunks = [];
  m.totalSamples = 0;

  if (!wavFile || elapsed < MIC_MIN_MANUAL_STOP_SEC) {
    setMicUiIdle();
    showToast("Keep listening for at least 1.5 seconds", "err");
    return;
  }

  const sessionId = ++m.sessionId;
  m.finalizing = true;
  setMicUiIdle();
  els.micBtn.disabled = true;

  const controller = new AbortController();
  state.identifyAbort = controller;
  showMicClip(wavFile, fmtMmss(Math.max(1, elapsed)));
  setScanning(true, "Identifying recorded microphone audio...");

  const res = await sendMicIdentifyProbe(wavFile, { allowHeavy: true, signal: controller.signal });
  if (m.sessionId !== sessionId) return;

  m.finalizing = false;
  if (state.identifyAbort === controller) state.identifyAbort = null;
  setScanning(false);
  els.micBtn.disabled = false;

  if (res.aborted) return;
  if (res.status === 401) {
    handleUnauthorized();
    renderIdentifyError("API key required to identify tracks.", 401);
    return;
  }
  if (!res.ok) {
    renderIdentifyError(res.detail || "Could not identify microphone audio.", res.status);
    return;
  }
  applyMicResult(res.data, wavFile, elapsed, { isFinal: true });
}

function setScanning(busy, statusText = "Decoding and fingerprinting audio...") {
  els.scanProgress.hidden = !busy;
  els.scanStatus.textContent = statusText;
  els.urlSubmit.disabled = busy;
  els.rescanBtn.disabled = busy;
}

function cancelActiveScan(announceCancel = true) {
  if (state.mic.starting || state.mic.active || state.mic.finalizing) {
    stopMicListening({ cancel: true, silent: !announceCancel });
  }
  if (state.identifyAbort) {
    const controller = state.identifyAbort;
    state.identifyAbort = null;
    controller.abort();
    setScanning(false);
    if (state.lastMode === "url" && !state.lastEmbedInfo) els.clipBar.hidden = true;
    if (announceCancel) {
      showToast("Scan cancelled");
      announce("Scan cancelled.");
    }
  }
}

function showFileClip(file, name, meta) {
  revokeLocalAudio();
  state.lastFile = file;
  state.lastUrl = "";
  state.lastMode = "file";
  state.localAudioUrl = URL.createObjectURL(file);
  els.localAudio.src = state.localAudioUrl;
  els.localAudio.hidden = false;
  els.clipName.textContent = name;
  els.clipMeta.textContent = meta;
  els.clipBar.hidden = false;
  updateScanHereButton();
}

async function runIdentifyRequest({ file = null, url = "" }) {
  const source = file || url;
  if (state.timestampSource && state.timestampSource !== source) {
    els.optTimestamp.value = "";
    syncTimestampInputWidth();
  }
  const opts = currentScanOpts();
  if (!Number.isFinite(opts.startSec)) {
    if (source !== (state.lastFile || state.lastUrl)) {
      // Load the new clip anyway, so fixing the time scans this one and not the previous one.
      cancelActiveScan(false);
      els.resultArea.hidden = true;
      state.activeMatchResponse = null;
      state.activeTimelineResponse = null;
      if (file) {
        showFileClip(file, file.name, fmtBytes(file.size));
      } else {
        revokeLocalAudio();
        state.lastFile = null;
        state.lastUrl = url;
        state.lastMode = "url";
        els.clipName.textContent = url;
        els.clipMeta.textContent = "";
        els.clipBar.hidden = false;
      }
    }
    els.optTimestamp.setAttribute("aria-invalid", "true");
    showToast("Invalid Start at timestamp. Use seconds (e.g. 45) or mm:ss (e.g. 1:30).", "err");
    els.optTimestamp.focus();
    return;
  }
  els.optTimestamp.removeAttribute("aria-invalid");
  state.timestampSource = els.optTimestamp.value ? source : null;

  cancelActiveScan(false);
  clearUrlHint();

  const controller = new AbortController();
  state.identifyAbort = controller;

  els.identifyError.hidden = true;
  els.resultArea.hidden = true;
  state.activeMatchResponse = null;
  state.activeTimelineResponse = null;
  state.lastScanOpts = opts;

  const form = new FormData();
  const fromSuffix = opts.startSec > 0 ? ` · from ${fmtMmss(opts.startSec)}` : "";
  if (file) {
    form.append("file", file, file.name);
    state.lastFile = file;
    state.lastUrl = "";
    state.lastMode = "file";
    els.clipName.textContent = file.name;
    els.clipMeta.textContent = `${fmtBytes(file.size)} · ${opts.timeline ? "Timeline scan" : "Single clip identify"}${fromSuffix}`;
    if (!state.localAudioUrl || els.localAudio.hidden) {
      revokeLocalAudio();
      state.localAudioUrl = URL.createObjectURL(file);
      els.localAudio.src = state.localAudioUrl;
      els.localAudio.hidden = false;
    }
    els.clipBar.hidden = false;
    updateScanHereButton();
  } else {
    form.append("url", url);
    state.lastUrl = url;
    state.lastFile = null;
    state.lastMode = "url";
    revokeLocalAudio();
    els.clipName.textContent = url;
    els.clipMeta.textContent = `${opts.timeline ? "Fetching URL for timeline scan" : "Fetching URL audio"}${fromSuffix}`;
    els.clipBar.hidden = false;
    loadUrlEmbed(url, opts.startSec, opts);
  }
  syncRescanVisibility();

  form.append("top_k", "8");
  form.append("speed_search", String(opts.speed));
  form.append("pitch_search", String(opts.pitch));
  form.append("timeline", String(opts.timeline));
  if (opts.startSec > 0) {
    form.append("timestamp", String(opts.startSec));
  }

  setScanning(
    true,
    opts.timeline
      ? "Scanning full recording timeline... Longer files take a little more time."
      : file && file.size >= 25 * 1024 * 1024
        ? "Decoding and fingerprinting audio... Larger files take a little more time."
        : file
          ? "Decoding and fingerprinting audio..."
          : "Fetching URL audio and fingerprinting..."
  );

  try {
    const res = await fetch("./identify", {
      method: "POST",
      headers: apiHeaders(),
      body: form,
      signal: controller.signal,
    });
    if (state.identifyAbort !== controller) return;

    if (res.status === 401) {
      handleUnauthorized();
      renderIdentifyError("API key required to identify tracks.", 401);
      return;
    }
    if (!res.ok) {
      let detail = `Server returned HTTP ${res.status}`;
      try {
        const err = await res.json();
        if (err?.detail) detail = err.detail;
      } catch {
        /* ignore */
      }
      renderIdentifyError(detail, res.status);
      return;
    }

    const data = await res.json();
    if (state.identifyAbort !== controller) return;
    const label = file ? file.name : url;
    if (opts.timeline) {
      state.activeTimelineResponse = data;
      state.selectedSegmentIdx = 0;
      renderTimelineResult();
      pushHistory(label, "timeline", data);
      announce(`Timeline finished: ${data.segments?.length || 0} songs found.`);
    } else {
      state.activeMatchResponse = data;
      state.selectedCandidateIdx = 0;
      renderIdentifyResult();
      pushHistory(label, "identify", data);
      if (data.matched && data.best) {
        announce(`Matched ${data.best.parsed?.title || data.best.name}, ${fmtPct(data.best.accuracy_pct)} confidence.`);
      } else {
        announce("No confident match found.");
      }
    }
  } catch (err) {
    if (err?.name === "AbortError" || state.identifyAbort !== controller) return;
    renderIdentifyError(err?.message || "Network error while identifying.", 0);
  } finally {
    if (state.identifyAbort === controller) {
      state.identifyAbort = null;
      setScanning(false);
    }
  }
}

/* Search Tracker */
async function tryFetchTrackIntoDb(entry, btn) {
  const labelSpan = btn.querySelector("span");
  const prevText = labelSpan ? labelSpan.textContent : "Try Adding to Database";
  btn.disabled = true;
  if (labelSpan) labelSpan.textContent = "Downloading & indexing...";
  try {
    const form = new FormData();
    form.append("sheet_tab", entry.sheet_tab || "Unreleased");
    form.append("sheet_row", String(entry.sheet_row));
    const res = await fetch("./api/database/fetch-track", {
      method: "POST",
      headers: apiHeaders(),
      body: form,
    });
    if (res.status === 401) {
      handleUnauthorized();
      showToast("Enter API key first.", "err");
      return;
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      showToast(data?.detail || `Could not add track (HTTP ${res.status})`, "err");
      return;
    }
    if (data?.health) applyHealthData(data.health);
    else await fetchHealth();

    const saved = data?.track;
    showToast(
      `Added ${saved?.parsed?.title || entry.name} (${data?.clips_added || 1} clip${data?.clips_added === 1 ? "" : "s"})`,
      "ok"
    );
    await runSearch();
    if (saved && (saved.track_id || saved.id)) {
      await openSearchDetail(saved.track_id || saved.id);
    }
  } catch (err) {
    showToast(err?.message || "Failed to add track to database", "err");
  } finally {
    btn.disabled = false;
    if (labelSpan) labelSpan.textContent = prevText;
  }
}

async function runSearch() {
  const q = els.searchInput.value.trim();
  const seq = ++state.searchSeq;
  if (!q) {
    els.searchResults.replaceChildren();
    clearSearchDetail();
    els.searchStatus.textContent = "Type to search Unreleased and Released tracker entries (including tracks not yet in your DB).";
    return;
  }
  els.searchStatus.textContent = "Searching...";
  try {
    const params = new URLSearchParams({ q });
    if (state.searchTabFilter !== "all") params.set("tab", state.searchTabFilter);
    if (state.searchDbStatusFilter !== "all") params.set("db_status", state.searchDbStatusFilter);
    const res = await fetch(`./api/search?${params.toString()}`, { headers: apiHeaders() });
    if (seq !== state.searchSeq) return;
    if (res.status === 401) {
      handleUnauthorized();
      clearSearchDetail();
      els.searchStatus.textContent = "API key required to search tracker.";
      return;
    }
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    const items = Array.isArray(data.results) ? data.results : [];
    els.searchResults.replaceChildren();
    if (!items.length) {
      clearSearchDetail();
      els.searchStatus.textContent = `No tracker songs matched "${q}".`;
      return;
    }
    const total = Math.max(items.length, Number(data.total) || 0);
    els.searchStatus.textContent =
      total > items.length
        ? `Showing the top ${items.length} of ${total} results for "${q}"`
        : `${items.length} result${items.length === 1 ? "" : "s"} for "${q}"`;

    for (const item of items) {
      const p = item.parsed || {};
      const isRel = (item.sheet_tab || "").toLowerCase() === "released";
      const inDb = item.in_db !== false;
      const clipCount = Number(item.clip_count || 0);
      const subParts = [
        formatCompactEra(item),
        p.producers?.length ? `prod. ${p.producers.join(", ")}` : null,
        item.available_length || null,
        item.quality &&
        !["yes", "no", "released", "lost", "soundcloud", "youtube", "digital", "physical release", "not available"].includes(
          item.quality.toLowerCase()
        )
          ? item.quality
          : null,
      ].filter(Boolean);

      const badges = el("div", { className: "search-row-badges" }, [
        clipCount > 1
          ? el("span", { className: "clip-count-chip", textContent: `${clipCount} clips` })
          : null,
        makeDbStatusChip(item),
        el("span", {
          className: `pill ${isRel ? "released" : "unreleased"}`,
          textContent: isRel ? "Released" : "Unreleased",
        }),
      ]);

      const rowBtn = el(
        "button",
        {
          className: "search-row",
          type: "button",
          onClick: async () => {
            els.searchResults.querySelectorAll(".search-row").forEach((n) => n.classList.remove("on"));
            rowBtn.classList.add("on");
            const dbState = getDbState(item);
            if (dbState === "in_db" && (item.track_id || item.id)) {
              state.searchSelectedMeta = { tab: item.sheet_tab, row: item.sheet_row, trackId: item.track_id || item.id };
              await openSearchDetail(item.track_id || item.id);
            } else {
              state.searchSelectedMeta = { tab: item.sheet_tab, row: item.sheet_row, trackId: 0 };
              revokePreviewBlob();
              els.searchDetail.replaceChildren(
                renderTrackCard(item, { mode: "search", isMatched: dbState === "linked_in_db" })
              );
              els.searchDetail.hidden = false;
              els.searchDetail.scrollIntoView({ behavior: "smooth", block: "nearest" });
              announce(`Loaded ${p.title || item.name}`);
            }
          },
        },
        [
          makeCoverElement(p.cover_url, item.era, "search-row-art", "search-row-mono", ""),
          el("div", { className: "search-row-copy" }, [
            el("span", {
              className: "search-row-title",
              textContent: `${p.title || item.name}${p.version_tag ? ` [${p.version_tag}]` : ""}`,
            }),
            el("span", { className: "search-row-sub", textContent: subParts.join(" · ") }),
          ]),
          badges,
        ]
      );
      els.searchResults.appendChild(el("li", {}, [rowBtn]));
    }
  } catch (err) {
    if (seq !== state.searchSeq) return;
    clearSearchDetail();
    els.searchStatus.textContent = `Search failed: ${err?.message || "unknown error"}`;
  }
}

async function openTrackerEntry(tab, row, trackId = 0, { switchToSearch = false } = {}) {
  if (switchToSearch) switchTab("search");
  if (Number(trackId) > 0) {
    await openSearchDetail(Number(trackId));
    return;
  }
  const seq = ++state.detailSeq;
  revokePreviewBlob();
  try {
    const params = new URLSearchParams({ tab: String(tab || "Unreleased"), row: String(row) });
    const res = await fetch(`./api/tracker/entry?${params.toString()}`, {
      headers: apiHeaders(),
    });
    if (res.status === 401) {
      handleUnauthorized();
      return;
    }
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const detail = await res.json();
    if (seq !== state.detailSeq) return;
    state.searchSelectedMeta = { tab: detail.sheet_tab, row: detail.sheet_row, trackId: 0 };
    const dbState = getDbState(detail);
    els.searchDetail.replaceChildren(
      renderTrackCard(detail, {
        mode: "search",
        isMatched: dbState === "in_db" || dbState === "linked_in_db",
        onSelectClip: (clipId, focusSel) => openSearchDetail(clipId, focusSel),
      })
    );
    els.searchDetail.hidden = false;
    els.searchDetail.scrollIntoView({ behavior: "smooth", block: "nearest" });
    announce(`Loaded ${detail.parsed?.title || detail.name}`);
  } catch (err) {
    if (seq !== state.detailSeq) return;
    showToast(err?.message || "Could not load linked tracker entry", "err");
  }
}

async function openSearchDetail(trackId, restoreFocusSelector = null) {
  const seq = ++state.detailSeq;
  revokePreviewBlob();
  try {
    const res = await fetch(`./api/tracks/${encodeURIComponent(trackId)}`, {
      headers: apiHeaders(),
    });
    if (res.status === 401) {
      handleUnauthorized();
      return;
    }
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const detail = await res.json();
    if (seq !== state.detailSeq) return;
    state.searchSelectedMeta = { tab: detail.sheet_tab, row: detail.sheet_row, trackId: Number(trackId) };
    els.searchDetail.replaceChildren(
      renderTrackCard(detail, {
        mode: "search",
        isMatched: true,
        onSelectClip: (clipId, focusSel) => openSearchDetail(clipId, focusSel),
      })
    );
    els.searchDetail.hidden = false;
    if (restoreFocusSelector) {
      const target = els.searchDetail.querySelector(restoreFocusSelector);
      if (target instanceof HTMLElement) target.focus({ preventScroll: true });
    } else {
      els.searchDetail.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
    announce(`Loaded ${detail.parsed?.title || detail.name}`);
  } catch (err) {
    if (seq !== state.detailSeq) return;
    showToast(err?.message || "Could not load track details", "err");
  }
}

/* Database Tab & Credits Modal */
function isSnapshotFilename(name) {
  return /\.(?:db\.xz|xz|zip|db|sqlite|sqlite3)$/i.test(String(name || ""));
}

function setNotice(targetEl, kind, title, body) {
  targetEl.className = `notice ${kind}`;
  targetEl.replaceChildren(
    el("p", { className: "notice-title", textContent: title }),
    body ? el("p", { className: "notice-body", textContent: body }) : null
  );
  targetEl.hidden = false;
}

function syncDbImportButton() {
  const hasSource = Boolean(state.dbFile || els.dbUrlInput.value.trim());
  const needsConfirm = state.indexedClips > 0;
  const confirmed = !needsConfirm || Boolean(els.dbReplaceConfirm.checked);
  els.dbImportBtn.disabled = state.dbImporting || !hasSource || !confirmed;
}

function selectDbFile(file) {
  state.dbFile = file || null;
  if (file) {
    els.dbUrlInput.value = "";
    els.dbDropzone.classList.add("has-file");
    els.dbFileLabel.textContent = file.name;
    els.dbFileSub.textContent = `${fmtBytes(file.size)} · Ready to validate and import`;
    els.dbImportNotice.hidden = true;
  } else {
    els.dbDropzone.classList.remove("has-file");
    els.dbFileLabel.textContent = "Choose or drop a .db.xz, .zip, or .db snapshot";
    els.dbFileSub.textContent = "Validated before replacing your active database.";
  }
  syncDbImportButton();
}

async function runDatabaseImport() {
  if (state.dbImporting) return;
  const urlVal = els.dbUrlInput.value.trim();
  if (!state.dbFile && !urlVal) return;
  if (state.indexedClips > 0 && !els.dbReplaceConfirm.checked) {
    showToast("Confirm replacing your current local database first.", "err");
    els.dbReplaceConfirm.focus();
    return;
  }

  state.dbImporting = true;
  els.dbImportNotice.hidden = true;
  els.dbImportProgress.hidden = false;
  els.dbImportStatus.textContent = state.dbFile
    ? "Uploading, extracting, validating, and rebuilding fast index... Large snapshots can take a minute."
    : "Downloading snapshot URL, validating, and rebuilding fast index...";
  syncDbImportButton();

  try {
    const form = new FormData();
    if (state.dbFile) {
      form.append("file", state.dbFile, state.dbFile.name);
    } else {
      form.append("url", urlVal);
    }
    const res = await fetch("./api/database/import", {
      method: "POST",
      headers: apiHeaders(),
      body: form,
    });
    if (res.status === 401) {
      handleUnauthorized();
      setNotice(els.dbImportNotice, "error", "API key required", "Enter the server X-API-Key above and try again.");
      return;
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      setNotice(
        els.dbImportNotice,
        "error",
        "Could not import database",
        data?.detail || `Server returned HTTP ${res.status}.`
      );
      return;
    }

    if (data?.stats) applyHealthData(data.stats);
    else await fetchHealth();

    selectDbFile(null);
    els.dbUrlInput.value = "";
    els.dbReplaceConfirm.checked = false;
    setNotice(
      els.dbImportNotice,
      "ok",
      "Database imported",
      `Loaded ${Number(data?.stats?.indexed_clips || 0).toLocaleString()} clips (${Number(data?.stats?.unique_songs || 0).toLocaleString()} unique songs) and rebuilt the fast index.`
    );
    showToast("Database imported and ready", "ok");
    announce("Database snapshot imported successfully.");
  } catch (err) {
    setNotice(
      els.dbImportNotice,
      "error",
      "Database import failed",
      err?.message || "Network error while importing snapshot."
    );
  } finally {
    state.dbImporting = false;
    els.dbImportProgress.hidden = true;
    syncDbImportButton();
  }
}

function syncAddTrackButton() {
  els.addTrackSubmit.disabled =
    state.addIndexing || !state.addSelectedEntry || !state.addAudioFile;
}

function renderSelectedTrackerEntry() {
  const entry = state.addSelectedEntry;
  if (!entry) {
    els.addSelectedEntry.hidden = true;
    els.addSelectedEntry.replaceChildren();
    syncAddTrackButton();
    return;
  }
  const p = entry.parsed || {};
  const isRel = (entry.sheet_tab || "").toLowerCase() === "released";
  const inDb = Boolean(entry.in_db);
  els.addSelectedEntry.replaceChildren(
    el("div", { className: "selected-entry-main" }, [
      makeCoverElement(p.cover_url, entry.era, "search-row-art", "search-row-mono", ""),
      el("div", { className: "selected-entry-copy" }, [
        el("strong", { textContent: `${p.title || entry.name}${p.version_tag ? ` [${p.version_tag}]` : ""}` }),
        el("span", {
          textContent: `${entry.era || "?"} · ${isRel ? "Released" : "Unreleased"} #${entry.sheet_row}${entry.available_length ? ` · ${entry.available_length}` : ""}`,
        }),
      ]),
      makeDbStatusChip(entry),
    ]),
    el(
      "button",
      {
        type: "button",
        className: "btn small",
        onClick: () => {
          state.addSelectedEntry = null;
          renderSelectedTrackerEntry();
          els.addTrackerSearch.focus();
        },
      },
      ["Change"]
    )
  );
  els.addSelectedEntry.hidden = false;
  syncAddTrackButton();
}

function selectAddAudioFile(file) {
  state.addAudioFile = file || null;
  if (file) {
    els.addAudioDrop.classList.add("has-file");
    els.addAudioLabel.textContent = file.name;
    els.addAudioSub.textContent = `${fmtBytes(file.size)}${file.size >= 25 * 1024 * 1024 ? " · Larger file — fingerprinting may take a little longer." : " · Ready to fingerprint and add."}`;
    els.addTrackNotice.hidden = true;
  } else {
    els.addAudioDrop.classList.remove("has-file");
    els.addAudioLabel.textContent = "Choose or drop an audio/video file";
    els.addAudioSub.textContent = "No file size limit locally — larger or longer files take a bit longer to fingerprint.";
  }
  syncAddTrackButton();
}

async function runTrackerCatalogSearch() {
  const q = els.addTrackerSearch.value.trim();
  const seq = ++state.addSearchSeq;
  if (!q) {
    els.addTrackerResults.replaceChildren();
    els.addTrackerStatus.textContent = "Search the live Yeat Tracker (Unreleased and Released, including unlinked rows).";
    return;
  }
  els.addTrackerStatus.textContent = "Searching tracker entries...";
  try {
    const params = new URLSearchParams({ q, limit: "25" });
    if (state.addTabFilter !== "all") params.set("tab", state.addTabFilter);
    const res = await fetch(`./api/tracker/entries?${params.toString()}`, {
      headers: apiHeaders(),
    });
    if (seq !== state.addSearchSeq) return;
    if (res.status === 401) {
      handleUnauthorized();
      els.addTrackerStatus.textContent = "Enter the server API key to search tracker entries.";
      return;
    }
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (seq !== state.addSearchSeq) return;
    const rows = Array.isArray(data.results) ? data.results : [];
    els.addTrackerResults.replaceChildren();
    if (!rows.length) {
      els.addTrackerStatus.textContent = `No tracker entries matched "${q}".`;
      return;
    }
    const srcLabel = data.source === "local" ? " (offline local DB fallback)" : "";
    els.addTrackerStatus.textContent = `Showing ${rows.length} match${rows.length === 1 ? "" : "es"}${srcLabel}. Click one to select it.`;
    for (const item of rows) {
      const p = item.parsed || {};
      const isRel = (item.sheet_tab || "").toLowerCase() === "released";
      const dbState = getDbState(item);
      const isUnavailable = dbState === "unavailable";
      const isAlreadyInDb = dbState === "in_db" || dbState === "linked_in_db";
      const isBlocked = isUnavailable || isAlreadyInDb;
      const subParts = [
        formatCompactEra(item),
        `#${item.sheet_row}`,
        item.available_length || null,
        isUnavailable ? "Not out — can't attach" : isAlreadyInDb ? "Already in DB" : null,
      ].filter(Boolean);
      const rowBtn = el(
        "button",
        {
          className: `search-row${isBlocked ? " blocked" : ""}`,
          type: "button",
          "aria-disabled": isBlocked ? "true" : undefined,
          onClick: () => {
            if (isUnavailable) {
              setNotice(
                els.addTrackNotice,
                "warn",
                "Track isn't out yet",
                "This file isn't out on the tracker (Confirmed, Rumored, Not Available, or Lost), so attaching audio makes no sense."
              );
              return;
            }
            if (isAlreadyInDb) {
              setNotice(
                els.addTrackNotice,
                "warn",
                "Already in database",
                "Only missing tracks can be added here."
              );
              return;
            }
            els.addTrackNotice.hidden = true;
            state.addSelectedEntry = item;
            els.addTrackerResults.replaceChildren();
            els.addTrackerStatus.textContent = "Tracker entry selected.";
            renderSelectedTrackerEntry();
            announce(`Selected ${p.title || item.name}`);
          },
        },
        [
          makeCoverElement(p.cover_url, item.era, "search-row-art", "search-row-mono", ""),
          el("div", { className: "search-row-copy" }, [
            el("strong", { textContent: `${p.title || item.name}${p.version_tag ? ` [${p.version_tag}]` : ""}` }),
            el("span", {
              className: "search-row-sub",
              textContent: subParts.join(" · "),
            }),
          ]),
          el("div", { className: "search-row-badges" }, [
            makeDbStatusChip(item),
            el("span", {
              className: `pill ${isRel ? "released" : "unreleased"}`,
              textContent: isRel ? "Released" : "Unreleased",
            }),
          ]),
        ]
      );
      els.addTrackerResults.appendChild(el("li", {}, [rowBtn]));
    }
  } catch (err) {
    if (seq !== state.addSearchSeq) return;
    els.addTrackerStatus.textContent = `Tracker search failed: ${err?.message || "unknown error"}`;
  }
}

async function runAddTrackToDb() {
  if (state.addIndexing || !state.addSelectedEntry || !state.addAudioFile) return;
  const entry = state.addSelectedEntry;
  state.addIndexing = true;
  els.addTrackNotice.hidden = true;
  els.addTrackProgress.hidden = false;
  els.addTrackStatus.textContent =
    state.addAudioFile.size >= 25 * 1024 * 1024
      ? "Decoding, fingerprinting, and rebuilding fast index... Larger files take a little longer."
      : "Decoding, fingerprinting, and rebuilding fast index...";
  syncAddTrackButton();

  try {
    const form = new FormData();
    form.append("file", state.addAudioFile, state.addAudioFile.name);
    form.append("sheet_tab", entry.sheet_tab || "Unreleased");
    form.append("sheet_row", String(entry.sheet_row));
    form.append("replace_existing", "false");

    const res = await fetch("./api/database/add-track", {
      method: "POST",
      headers: apiHeaders(),
      body: form,
    });
    if (res.status === 401) {
      handleUnauthorized();
      setNotice(els.addTrackNotice, "error", "API key required", "Enter the server X-API-Key above and try again.");
      return;
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      setNotice(
        els.addTrackNotice,
        "error",
        "Could not add file",
        data?.detail || `Server returned HTTP ${res.status}.`
      );
      return;
    }

    if (data?.health) applyHealthData(data.health);
    else await fetchHealth();

    const savedTitle = data?.track?.parsed?.title || entry.parsed?.title || entry.name;
    setNotice(
      els.addTrackNotice,
      "ok",
      `Added ${savedTitle}`,
      `Indexed ${Number(data?.landmarks_added || 0).toLocaleString()} landmarks (${fmtMmss(data?.duration_sec || 0)}) and rebuilt the fast index.`
    );
    state.addSelectedEntry = { ...entry, in_db: true, db_state: "in_db" };
    renderSelectedTrackerEntry();
    selectAddAudioFile(null);
    showToast(`Added ${savedTitle} to database`, "ok");
    announce(`Added ${savedTitle} to local database.`);
  } catch (err) {
    setNotice(
      els.addTrackNotice,
      "error",
      "Could not add file",
      err?.message || "Network error while indexing track."
    );
  } finally {
    state.addIndexing = false;
    els.addTrackProgress.hidden = true;
    syncAddTrackButton();
  }
}

function applySyncStatus(syncData) {
  if (!syncData) return;
  const status = String(syncData.status || "idle");
  const isRunning = status === "running" || syncData.queued === true;
  state.syncRunning = isRunning;

  if (typeof syncData.auto_sync_enabled === "boolean" && els.syncAutoToggle) {
    els.syncAutoToggle.checked = syncData.auto_sync_enabled;
  }
  if (els.syncStartBtn) els.syncStartBtn.disabled = isRunning;
  if (els.syncCancelBtn) els.syncCancelBtn.hidden = !isRunning;
  if (els.syncProgress) els.syncProgress.hidden = !isRunning;

  if (isRunning) {
    const phase = String(syncData.phase || "fetching");
    const done = Number(syncData.processed || 0);
    const total = Number(syncData.total || 0);
    const added = Number(syncData.newly_indexed || 0);
    const failed = Number(syncData.failed || 0);
    const cur = syncData.current_name ? ` — ${syncData.current_name}` : "";
    let msg = "Fetching latest Yeat Tracker sheets...";
    if (phase === "indexing") {
      msg = total > 0
        ? `Syncing ${done} / ${total} (${added} added${failed ? `, ${failed} failed` : ""})${cur}`
        : "Checking which tracker tracks are missing...";
    } else if (phase === "rebuilding") {
      msg = "Rebuilding fast memory-mapped index...";
    } else if (phase === "cancelling") {
      msg = "Cancelling after current track finishes...";
    }
    if (els.syncStatusText) els.syncStatusText.textContent = msg;
    if (els.syncNotice) els.syncNotice.hidden = true;
    return;
  }

  clearTimeout(state.syncPollTimer);
  state.syncPollTimer = null;

  if (status === "done" && els.syncNotice) {
    const added = Number(syncData.newly_indexed || 0);
    const failed = Number(syncData.failed || 0);
    const pruned = Number(syncData.pruned_stale || 0);
    const already = Number(syncData.already_indexed || 0);
    setNotice(
      els.syncNotice,
      failed > 0 && added === 0 ? "warn" : "ok",
      added > 0 ? `Synced ${added} new track${added === 1 ? "" : "s"}` : "Database is up to date",
      `Already indexed: ${already.toLocaleString()} · Added: ${added.toLocaleString()} · Removed stale: ${pruned.toLocaleString()} · Failed: ${failed.toLocaleString()}.`
    );
  } else if (status === "cancelled" && els.syncNotice) {
    const added = Number(syncData.newly_indexed || 0);
    setNotice(
      els.syncNotice,
      "warn",
      "Sync cancelled",
      `Saved ${added.toLocaleString()} new track${added === 1 ? "" : "s"} before stopping.`
    );
  } else if (status === "error" && els.syncNotice) {
    setNotice(
      els.syncNotice,
      "error",
      "Sync failed",
      syncData.error || "Check server terminal logs and try again."
    );
  }
}

async function pollSyncStatus({ scheduleNext = true } = {}) {
  try {
    const res = await fetch("./api/database/sync/status", { headers: apiHeaders() });
    if (res.status === 401) return;
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    const wasRunning = state.syncRunning;
    if (data?.health) applyHealthData(data.health);
    if (data?.sync) {
      applySyncStatus(data.sync);
      if (state.syncRunning && scheduleNext) {
        clearTimeout(state.syncPollTimer);
        state.syncPollTimer = setTimeout(() => pollSyncStatus({ scheduleNext: true }), 1200);
      } else if (wasRunning && !state.syncRunning) {
        await finishSyncInSearch(data.sync);
      }
    }
  } catch {
    if (state.syncRunning && scheduleNext) {
      clearTimeout(state.syncPollTimer);
      state.syncPollTimer = setTimeout(() => pollSyncStatus({ scheduleNext: true }), 3000);
    }
  }
}

async function finishSyncInSearch(sync) {
  const added = Number(sync.newly_indexed || 0);
  const removed = Number(sync.pruned_stale || 0);
  const fromRefresh = state.refreshSyncPending;
  state.refreshSyncPending = false;
  if (els.searchInput.value.trim()) await runSearch();
  // Reloading the card would cut off a preview that is playing.
  const previewPlaying = state.activePreviewAudio && !state.activePreviewAudio.paused;
  if ((added || removed || fromRefresh) && state.searchSelectedMeta && !els.searchDetail.hidden && !previewPlaying) {
    // Open it by row, since the clip that was selected may be gone.
    const { tab, row, trackId } = state.searchSelectedMeta;
    await openTrackerEntry(tab, row, removed ? 0 : trackId || 0);
  }
  if (!fromRefresh) return;
  const failed = Number(sync.failed || 0);
  if (sync.status === "error") showToast("Could not add new tracker clips. Try again from the Database tab.", "err");
  else if (added) showToast(`Added ${added} new clip${added === 1 ? "" : "s"} from the tracker`, "ok");
  else if (failed) showToast(`Could not download ${failed} new clip${failed === 1 ? "" : "s"}`, "err");
  else if (sync.status === "done") showToast("Your database is up to date", "ok");
}

async function startTrackerSync() {
  if (state.syncRunning) return;
  try {
    const form = new FormData();
    form.append("retry_failed", String(Boolean(els.syncRetryFailed?.checked)));
    const res = await fetch("./api/database/sync/start", {
      method: "POST",
      headers: apiHeaders(),
      body: form,
    });
    if (res.status === 401) {
      handleUnauthorized();
      setNotice(els.syncNotice, "error", "API key required", "Enter the server X-API-Key above and try again.");
      return;
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      setNotice(els.syncNotice, "error", "Could not start sync", data?.detail || `HTTP ${res.status}`);
      return;
    }
    applySyncStatus(data.sync);
    clearTimeout(state.syncPollTimer);
    state.syncPollTimer = setTimeout(() => pollSyncStatus({ scheduleNext: true }), 800);
  } catch (err) {
    setNotice(els.syncNotice, "error", "Could not start sync", err?.message || "Network error.");
  }
}

async function cancelTrackerSync() {
  try {
    const res = await fetch("./api/database/sync/cancel", {
      method: "POST",
      headers: apiHeaders(),
    });
    if (res.ok) {
      const data = await res.json();
      if (data?.sync) applySyncStatus(data.sync);
    }
  } catch {
    showToast("Could not send cancel request", "err");
  }
}

async function refreshLiveTrackerMetadata() {
  if (state.trackerRefreshing || !els.refreshTrackerBtn) return;
  state.trackerRefreshing = true;
  const prevText = els.refreshTrackerBtn.textContent;
  els.refreshTrackerBtn.disabled = true;
  els.refreshTrackerBtn.textContent = "Refreshing...";
  try {
    const res = await fetch("./api/tracker/refresh", {
      method: "POST",
      headers: apiHeaders(),
    });
    if (res.status === 401) {
      handleUnauthorized();
      showToast("Enter API key first.", "err");
      return;
    }
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const { source, sync } = await res.json();
    if (sync?.status === "running" || sync?.queued) {
      showToast("Tracker refreshed. Checking for new clips...", "ok");
      state.refreshSyncPending = true;
      applySyncStatus(sync);
      clearTimeout(state.syncPollTimer);
      state.syncPollTimer = setTimeout(() => pollSyncStatus({ scheduleNext: true }), 800);
    } else if (source === "live") showToast("Tracker refreshed", "ok");
    else showToast("Could not reach the live tracker. Showing the last loaded data.", "err");
    if (els.searchInput.value.trim()) await runSearch();
    if (state.searchSelectedMeta && !els.searchDetail.hidden) {
      const { tab, row, trackId } = state.searchSelectedMeta;
      await openTrackerEntry(tab, row, trackId || 0);
    }
  } catch (err) {
    showToast(err?.message || "Could not refresh tracker metadata", "err");
  } finally {
    state.trackerRefreshing = false;
    els.refreshTrackerBtn.disabled = false;
    els.refreshTrackerBtn.textContent = prevText;
  }
}

function openAckModal(infoMode = false) {
  state.ackModalOpen = true;
  state.ackInfoMode = infoMode;
  els.ackModal.hidden = false;
  if (els.appWrap) els.appWrap.inert = true;
  if (infoMode) {
    if (els.ackTitle) els.ackTitle.textContent = "About";
    if (els.ackCheckWrap) els.ackCheckWrap.hidden = true;
    els.ackContinue.hidden = true;
    els.ackClose.hidden = false;
    els.ackClose.focus();
  } else {
    if (els.ackTitle) els.ackTitle.textContent = "Before you start";
    if (els.ackCheckWrap) els.ackCheckWrap.hidden = false;
    els.ackContinue.hidden = false;
    els.ackCheckbox.checked = false;
    els.ackContinue.disabled = true;
    els.ackClose.hidden = true;
    const card = els.ackModal.querySelector(".modal-card");
    if (card instanceof HTMLElement) card.focus();
  }
}

function closeAckModal() {
  state.ackModalOpen = false;
  els.ackModal.hidden = true;
  if (els.appWrap) els.appWrap.inert = false;
  if (state.ackInfoMode) {
    els.creditsBtn.focus();
  } else {
    els.dropzone.focus();
  }
}

/* Event Bindings */
els.tabIdentify.addEventListener("click", () => switchTab("identify"));
els.tabSearch.addEventListener("click", () => switchTab("search"));
els.tabDatabase.addEventListener("click", () => switchTab("database"));
els.emptyDbOpenBtn.addEventListener("click", () => switchTab("database"));

document.querySelector(".tabs")?.addEventListener("keydown", (e) => {
  handleTablistArrowKeys(e, e.currentTarget, ".tab", (nextIdx) => {
    const order = ["identify", "search", "database"];
    switchTab(order[nextIdx] || "identify", { focus: true });
  });
});

// Modal events
els.ackCheckbox.addEventListener("change", () => {
  els.ackContinue.disabled = !els.ackCheckbox.checked;
});
els.ackContinue.addEventListener("click", () => {
  if (!els.ackCheckbox.checked) return;
  try {
    localStorage.setItem(ACK_STORAGE, "1");
  } catch {
    /* ignore storage errors */
  }
  closeAckModal();
});
els.ackClose.addEventListener("click", () => {
  if (state.ackInfoMode) closeAckModal();
});
els.creditsBtn.addEventListener("click", () => openAckModal(true));
els.refreshTrackerBtn?.addEventListener("click", refreshLiveTrackerMetadata);
els.syncStartBtn?.addEventListener("click", startTrackerSync);
els.syncCancelBtn?.addEventListener("click", cancelTrackerSync);
els.syncAutoToggle?.addEventListener("change", async () => {
  const form = new FormData();
  form.append("enabled", String(Boolean(els.syncAutoToggle.checked)));
  try {
    const res = await fetch("./api/database/auto-sync", {
      method: "POST",
      headers: apiHeaders(),
      body: form,
    });
    if (res.status === 401) {
      handleUnauthorized();
      return;
    }
    showToast(
      els.syncAutoToggle.checked ? "Background auto-sync enabled" : "Background auto-sync paused",
      "ok"
    );
  } catch {
    showToast("Could not update auto-sync setting", "err");
  }
});
window.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && state.ackModalOpen && state.ackInfoMode) {
    closeAckModal();
  }
});

// Database snapshot events
els.dbDropzone.addEventListener("click", () => els.dbFileInput.click());
els.dbDropzone.addEventListener("keydown", (e) => {
  if (e.key === "Enter" || e.key === " ") {
    e.preventDefault();
    els.dbFileInput.click();
  }
});
els.dbFileInput.addEventListener("change", () => {
  const file = els.dbFileInput.files?.[0];
  if (file) selectDbFile(file);
  els.dbFileInput.value = "";
});
els.dbUrlInput.addEventListener("input", () => {
  if (els.dbUrlInput.value.trim() && state.dbFile) selectDbFile(null);
  els.dbImportNotice.hidden = true;
  syncDbImportButton();
});
els.dbReplaceConfirm.addEventListener("change", syncDbImportButton);
els.dbImportForm.addEventListener("submit", (e) => {
  e.preventDefault();
  runDatabaseImport();
});

// Add-track events
els.addTrackerSearch.addEventListener("input", () => {
  clearTimeout(state.addSearchTimer);
  state.addSearchTimer = setTimeout(runTrackerCatalogSearch, 240);
});
document.querySelectorAll("#view-database .db-filter-chip").forEach((chip) => {
  chip.addEventListener("click", () => {
    document.querySelectorAll("#view-database .db-filter-chip").forEach((c) => {
      c.classList.remove("on");
      c.setAttribute("aria-pressed", "false");
    });
    chip.classList.add("on");
    chip.setAttribute("aria-pressed", "true");
    state.addTabFilter = chip.dataset.tab || "all";
    runTrackerCatalogSearch();
  });
});
els.addAudioDrop.addEventListener("click", () => els.addAudioInput.click());
els.addAudioDrop.addEventListener("keydown", (e) => {
  if (e.key === "Enter" || e.key === " ") {
    e.preventDefault();
    els.addAudioInput.click();
  }
});
els.addAudioInput.addEventListener("change", () => {
  const file = els.addAudioInput.files?.[0];
  if (file) selectAddAudioFile(file);
  els.addAudioInput.value = "";
});
els.addTrackSubmit.addEventListener("click", runAddTrackToDb);

els.apiKeyBtn.addEventListener("click", () => {
  els.authBanner.hidden = !els.authBanner.hidden;
  clearAuthHint();
  if (!els.authBanner.hidden) els.apiKeyInput.focus();
});

els.apiKeyInput.addEventListener("input", clearAuthHint);

els.apiKeyForm.addEventListener("submit", (e) => {
  e.preventDefault();
  const key = els.apiKeyInput.value.trim();
  if (!key) {
    els.authHint.textContent = "Enter an API key, or use Clear to remove a saved key.";
    els.authHint.hidden = false;
    els.apiKeyInput.focus();
    return;
  }
  clearAuthHint();
  state.apiKey = key;
  sessionStorage.setItem(SESSION_KEY_STORAGE, state.apiKey);
  els.authBanner.hidden = true;
  showToast("API key saved for this session", "ok");
  checkAppUpdateStatus();
});

els.apiKeyClear.addEventListener("click", () => {
  clearAuthHint();
  state.apiKey = "";
  els.apiKeyInput.value = "";
  sessionStorage.removeItem(SESSION_KEY_STORAGE);
  showToast("API key cleared");
});

els.dropzone.addEventListener("click", () => els.fileInput.click());
els.dropzone.addEventListener("keydown", (e) => {
  if (e.key === "Enter" || e.key === " ") {
    e.preventDefault();
    els.fileInput.click();
  }
});

els.fileInput.addEventListener("change", () => {
  const file = els.fileInput.files?.[0];
  if (file) {
    stopMicListening({ cancel: true, silent: true });
    revokeLocalAudio();
    switchTab("identify");
    runIdentifyRequest({ file });
  }
  els.fileInput.value = "";
});

els.micBtn.addEventListener("click", () => {
  if (state.mic.active) {
    stopMicListening({ cancel: false });
  } else if (!state.mic.finalizing) {
    startMicListening();
  }
});

els.micCancel.addEventListener("click", () => {
  stopMicListening({ cancel: true });
});

els.micDeviceSelect.addEventListener("change", () => {
  state.mic.deviceId = els.micDeviceSelect.value || "";
  if (state.mic.active) {
    stopMicListening({ cancel: true, silent: true });
    startMicListening();
  }
});

window.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && (state.mic.starting || state.mic.active) && !state.ackModalOpen) {
    stopMicListening({ cancel: true });
  }
});

window.addEventListener("beforeunload", () => {
  if (state.mic.active || state.mic.finalizing) {
    stopMicListening({ cancel: true, silent: true });
  }
});

els.urlInput.addEventListener("input", clearUrlHint);

els.urlForm.addEventListener("submit", (e) => {
  e.preventDefault();
  const raw = els.urlInput.value.trim();
  const url = extractPastedUrl(raw);
  if (!url) {
    els.urlInput.setAttribute("aria-invalid", "true");
    els.urlHint.textContent = "Paste a valid http(s) audio or video link, or drop a file above.";
    els.urlHint.hidden = false;
    els.urlInput.focus();
    return;
  }
  if (url !== raw) els.urlInput.value = url;
  stopMicListening({ cancel: true, silent: true });
  runIdentifyRequest({ url });
});

[els.optTimeline, els.optSpeed, els.optPitch].forEach((cb) => {
  cb.addEventListener("change", syncRescanVisibility);
});

els.optTimestamp.addEventListener("input", () => {
  state.timestampSource = null;
  els.optTimestamp.removeAttribute("aria-invalid");
  syncTimestampInputWidth();
  syncRescanVisibility();
});

els.optTimestamp.addEventListener("keydown", (e) => {
  if (e.key !== "Enter") return;
  e.preventDefault();
  if (state.lastMode === "file" && state.lastFile) {
    runIdentifyRequest({ file: state.lastFile });
  } else if (state.lastMode === "url" && state.lastUrl) {
    runIdentifyRequest({ url: state.lastUrl });
  }
});

els.clipScanHere.addEventListener("click", () => {
  const media = getActiveNativeMedia();
  if (!media) return;
  const curSec = Math.max(0, Math.floor(Number(media.currentTime) || 0));
  els.optTimestamp.value = fmtMmss(curSec);
  state.timestampSource = null;
  els.optTimestamp.removeAttribute("aria-invalid");
  syncTimestampInputWidth();
  if (state.lastMode === "file" && state.lastFile) {
    runIdentifyRequest({ file: state.lastFile });
  } else if (state.lastMode === "url" && state.lastUrl) {
    runIdentifyRequest({ url: state.lastUrl });
  }
});

els.clipEmbedToggle.addEventListener("click", () => {
  state.embedVisible = !state.embedVisible;
  applyEmbedVisibility();
});

els.rescanBtn.addEventListener("click", () => {
  if (state.lastMode === "file" && state.lastFile) {
    runIdentifyRequest({ file: state.lastFile });
  } else if (state.lastMode === "url" && state.lastUrl) {
    runIdentifyRequest({ url: state.lastUrl });
  }
});

els.scanCancel.addEventListener("click", () => cancelActiveScan(true));

els.clipClear.addEventListener("click", () => {
  stopMicListening({ cancel: true, silent: true });
  cancelActiveScan(false);
  clearUrlHint();
  els.urlInput.value = "";
  els.optTimestamp.value = "";
  els.optTimestamp.removeAttribute("aria-invalid");
  syncTimestampInputWidth();
  state.lastFile = null;
  state.lastUrl = "";
  state.lastMode = null;
  state.lastScanOpts = null;
  state.activeMatchResponse = null;
  state.activeTimelineResponse = null;
  state.activeHistoryIdx = -1;
  revokeLocalAudio();
  revokePreviewBlob();
  els.clipBar.hidden = true;
  els.rescanBtn.hidden = true;
  els.identifyError.hidden = true;
  els.resultArea.hidden = true;
  els.resultArea.replaceChildren();
  renderHistory();
  announce("Cleared current clip and results.");
});

els.localAudio.addEventListener("play", () => {
  if (!els.localVideo.paused) els.localVideo.pause();
  if (state.activePreviewAudio && !state.activePreviewAudio.paused) {
    state.activePreviewAudio.pause();
  }
});
els.localAudio.addEventListener("timeupdate", updateScanHereButton);
els.localAudio.addEventListener("seeked", updateScanHereButton);
els.localAudio.addEventListener("loadedmetadata", updateScanHereButton);
els.localVideo.addEventListener("play", () => {
  if (!els.localAudio.paused) els.localAudio.pause();
  if (state.activePreviewAudio && !state.activePreviewAudio.paused) {
    state.activePreviewAudio.pause();
  }
});
els.localVideo.addEventListener("timeupdate", updateScanHereButton);
els.localVideo.addEventListener("seeked", updateScanHereButton);
els.localVideo.addEventListener("loadedmetadata", updateScanHereButton);

els.historyClear.addEventListener("click", () => {
  state.history = [];
  state.activeHistoryIdx = -1;
  renderHistory();
  showToast("Session history cleared");
});

// Window-level drag & drop
function hasFiles(e) {
  return Array.from(e.dataTransfer?.types || []).includes("Files");
}

window.addEventListener("dragenter", (e) => {
  if (!hasFiles(e) || state.ackModalOpen) return;
  e.preventDefault();
  state.dragDepth += 1;
  els.dragOverlay.hidden = false;
  els.dropzone.classList.add("active");
});

window.addEventListener("dragover", (e) => {
  if (!hasFiles(e)) return;
  e.preventDefault();
  if (e.dataTransfer) e.dataTransfer.dropEffect = "copy";
});

window.addEventListener("dragleave", (e) => {
  if (!hasFiles(e)) return;
  state.dragDepth = Math.max(0, state.dragDepth - 1);
  if (state.dragDepth === 0) {
    els.dragOverlay.hidden = true;
    els.dropzone.classList.remove("active");
  }
});

window.addEventListener("drop", (e) => {
  if (!hasFiles(e)) return;
  e.preventDefault();
  state.dragDepth = 0;
  els.dragOverlay.hidden = true;
  els.dropzone.classList.remove("active");
  if (state.ackModalOpen) return;
  const file = e.dataTransfer?.files?.[0];
  if (!file) return;
  if (isSnapshotFilename(file.name)) {
    switchTab("database");
    selectDbFile(file);
    return;
  }
  if (!els.viewDatabase.hidden && state.addSelectedEntry) {
    selectAddAudioFile(file);
    return;
  }
  stopMicListening({ cancel: true, silent: true });
  revokeLocalAudio();
  switchTab("identify");
  runIdentifyRequest({ file });
});

// Clipboard paste (files or URLs)
window.addEventListener("paste", (e) => {
  if (state.ackModalOpen) return;
  const tag = document.activeElement?.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA") return;
  const file = Array.from(e.clipboardData?.files || [])[0];
  if (file) {
    e.preventDefault();
    if (isSnapshotFilename(file.name)) {
      switchTab("database");
      selectDbFile(file);
      return;
    }
    stopMicListening({ cancel: true, silent: true });
    revokeLocalAudio();
    switchTab("identify");
    runIdentifyRequest({ file });
    return;
  }
  const text = extractPastedUrl(e.clipboardData?.getData("text/plain") || "");
  if (text) {
    e.preventDefault();
    stopMicListening({ cancel: true, silent: true });
    switchTab("identify");
    els.urlInput.value = text;
    runIdentifyRequest({ url: text });
  }
});

// Search events
els.searchInput.addEventListener("input", () => {
  clearTimeout(state.searchTimer);
  state.searchTimer = setTimeout(runSearch, 220);
});

document.querySelectorAll("#view-search .filter-chip").forEach((chip) => {
  chip.addEventListener("click", () => {
    document.querySelectorAll("#view-search .filter-chip").forEach((c) => {
      c.classList.remove("on");
      c.setAttribute("aria-pressed", "false");
    });
    chip.classList.add("on");
    chip.setAttribute("aria-pressed", "true");
    state.searchTabFilter = chip.dataset.tab || "all";
    clearSearchDetail();
    runSearch();
  });
});

document.querySelectorAll("#view-search .db-status-chip").forEach((chip) => {
  chip.addEventListener("click", () => {
    document.querySelectorAll("#view-search .db-status-chip").forEach((c) => {
      c.classList.remove("on");
      c.setAttribute("aria-pressed", "false");
    });
    chip.classList.add("on");
    chip.setAttribute("aria-pressed", "true");
    state.searchDbStatusFilter = chip.dataset.dbStatus || "all";
    clearSearchDetail();
    runSearch();
  });
});

async function checkAppUpdateStatus() {
  if (!els.appUpdateBtn) return;
  try {
    const res = await fetch("./api/app/update-status", { headers: apiHeaders() });
    if (!res.ok) {
      els.appUpdateBtn.hidden = true;
      return;
    }
    const data = await res.json();
    const behind = Number(data?.commits_behind || 0);
    if (data?.update_available && data?.can_auto_update && behind > 0) {
      els.appUpdateBtn.textContent = `Update (${behind})`;
      const subjects = Array.isArray(data.behind_subjects) ? data.behind_subjects.slice(0, 3) : [];
      els.appUpdateBtn.title = subjects.length
        ? `New commit(s) available:\n${subjects.map((s) => `• ${s}`).join("\n")}`
        : `${behind} new commit(s) available from origin`;
      els.appUpdateBtn.disabled = false;
      els.appUpdateBtn.hidden = false;
    } else {
      els.appUpdateBtn.hidden = true;
    }
  } catch {
    els.appUpdateBtn.hidden = true;
  }
}

async function runAppUpdate() {
  if (!els.appUpdateBtn || state.appUpdating) return;
  state.appUpdating = true;
  els.appUpdateBtn.disabled = true;
  els.appUpdateBtn.textContent = "Updating...";
  try {
    const res = await fetch("./api/app/update", {
      method: "POST",
      headers: apiHeaders(),
    });
    if (res.status === 401) {
      handleUnauthorized();
      showToast("Enter API key first to update.", "err");
      return;
    }
    if (!res.ok) {
      throw new Error(`HTTP ${res.status}`);
    }
    const data = await res.json();
    if (data?.updated) {
      els.appUpdateBtn.hidden = true;
      if (data.restart_required) {
        showToast(
          `Updated to ${data.new_commit} — restart Start GUI to apply Python changes`,
          "ok"
        );
        announce(`Updated to ${data.new_commit}. Restart Start GUI to apply Python changes.`);
      } else {
        showToast(`Updated to ${data.new_commit} — reloading...`, "ok");
        announce(`Updated to ${data.new_commit}. Reloading page.`);
        setTimeout(() => window.location.reload(), 1200);
      }
    } else {
      showToast(data?.message || data?.error || "Could not update automatically.", "err");
      checkAppUpdateStatus();
    }
  } catch (err) {
    showToast(err?.message || "Update request failed.", "err");
    els.appUpdateBtn.disabled = false;
    checkAppUpdateStatus();
  } finally {
    state.appUpdating = false;
  }
}

if (els.appUpdateBtn) {
  els.appUpdateBtn.addEventListener("click", runAppUpdate);
}

// Init
syncTimestampInputWidth();
if (els.pasteKbd && /Mac|iPhone|iPad|iPod/i.test(navigator.platform || navigator.userAgent)) {
  els.pasteKbd.textContent = "Cmd+V";
}
try {
  if (localStorage.getItem(ACK_STORAGE) !== "1") {
    openAckModal(false);
  }
} catch {
  openAckModal(false);
}
if (state.apiKey) els.apiKeyInput.value = state.apiKey;
fetchHealth();
checkAppUpdateStatus();
pollSyncStatus({ scheduleNext: true });
