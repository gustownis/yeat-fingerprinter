const SESSION_KEY_STORAGE = "yeat_fp_api_key";
const SVG_NS = "http://www.w3.org/2000/svg";

const state = {
  apiKey: sessionStorage.getItem(SESSION_KEY_STORAGE) || "",
  authRequired: false,
  lastFile: null,
  lastUrl: "",
  lastMode: null, // "file" | "url"
  localAudioUrl: null,
  previewBlobUrl: null,
  activePreviewTrackId: null,
  activePreviewAudio: null,
  activeMatchResponse: null,
  selectedCandidateIdx: 0,
  activeTimelineResponse: null,
  selectedSegmentIdx: 0,
  searchTabFilter: "all",
  searchTimer: null,
  searchSeq: 0,
  history: [],
  dragDepth: 0,
  toastTimer: null,
};

const els = {
  healthDot: document.getElementById("health-dot"),
  healthText: document.getElementById("health-text"),
  syncMeta: document.getElementById("sync-meta"),
  footStats: document.getElementById("foot-stats"),
  apiKeyBtn: document.getElementById("api-key-btn"),
  authBanner: document.getElementById("auth-banner"),
  apiKeyForm: document.getElementById("api-key-form"),
  apiKeyInput: document.getElementById("api-key-input"),
  apiKeyClear: document.getElementById("api-key-clear"),
  tabIdentify: document.getElementById("tab-identify"),
  tabSearch: document.getElementById("tab-search"),
  viewIdentify: document.getElementById("view-identify"),
  viewSearch: document.getElementById("view-search"),
  dragOverlay: document.getElementById("drag-overlay"),
  dropzone: document.getElementById("dropzone"),
  fileInput: document.getElementById("file-input"),
  urlForm: document.getElementById("url-form"),
  urlInput: document.getElementById("url-input"),
  urlSubmit: document.getElementById("url-submit"),
  optTimeline: document.getElementById("opt-timeline"),
  optSpeed: document.getElementById("opt-speed"),
  optPitch: document.getElementById("opt-pitch"),
  rescanBtn: document.getElementById("rescan-btn"),
  clipBar: document.getElementById("clip-bar"),
  clipName: document.getElementById("clip-name"),
  clipMeta: document.getElementById("clip-meta"),
  clipClear: document.getElementById("clip-clear"),
  localAudio: document.getElementById("local-audio"),
  scanProgress: document.getElementById("scan-progress"),
  scanStatus: document.getElementById("scan-status"),
  identifyError: document.getElementById("identify-error"),
  resultArea: document.getElementById("result-area"),
  historyWrap: document.getElementById("history-wrap"),
  historyCount: document.getElementById("history-count"),
  historyList: document.getElementById("history-list"),
  searchInput: document.getElementById("search-input"),
  searchStatus: document.getElementById("search-status"),
  searchResults: document.getElementById("search-results"),
  searchDetail: document.getElementById("search-detail"),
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
  play: () => svgIcon([{ d: "M5 3l14 9-14 9V3z" }], "0 0 24 24", { fill: "currentColor" }),
  pause: () =>
    svgIcon(
      [
        { tag: "rect", x: "6", y: "4", width: "4", height: "16", rx: "1" },
        { tag: "rect", x: "14", y: "4", width: "4", height: "16", rx: "1" },
      ],
      "0 0 24 24",
      { fill: "currentColor" }
    ),
};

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

function fmtMmss(sec) {
  const s = Math.max(0, Math.round(Number(sec) || 0));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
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

async function copyText(text, btn, originalLabel) {
  try {
    await navigator.clipboard.writeText(text);
    showToast("Copied to clipboard", "ok");
    if (btn) {
      btn.classList.add("copied");
      const prev = btn.textContent;
      btn.textContent = "Copied";
      setTimeout(() => {
        btn.classList.remove("copied");
        btn.textContent = originalLabel || prev;
      }, 1600);
    }
  } catch {
    showToast("Could not copy to clipboard", "err");
  }
}

function revokeLocalAudio() {
  if (state.localAudioUrl) {
    URL.revokeObjectURL(state.localAudioUrl);
    state.localAudioUrl = null;
  }
  els.localAudio.pause();
  els.localAudio.removeAttribute("src");
  els.localAudio.hidden = true;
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

function switchTab(tab) {
  const isId = tab === "identify";
  els.tabIdentify.classList.toggle("on", isId);
  els.tabIdentify.setAttribute("aria-selected", String(isId));
  els.viewIdentify.hidden = !isId;
  els.tabSearch.classList.toggle("on", !isId);
  els.tabSearch.setAttribute("aria-selected", String(!isId));
  els.viewSearch.hidden = isId;
  if (!isId && !els.searchInput.value) {
    els.searchInput.focus();
  }
}

async function fetchHealth() {
  try {
    const res = await fetch("./health");
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    state.authRequired = Boolean(data.auth_required);
    els.apiKeyBtn.hidden = !state.authRequired;
    if (state.authRequired && !state.apiKey) {
      els.authBanner.hidden = false;
    }

    const clips = Number(data.indexed_clips || 0).toLocaleString();
    const songs = Number(data.unique_songs || 0).toLocaleString();
    const idxText = data.fast_index_ready ? `CSR v${data.fast_index_version || 2}` : "SQLite";
    els.healthDot.className = `status-dot ${data.fast_index_ready ? "ok" : "warn"}`;
    els.healthText.textContent = `${clips} clips · ${idxText}`;
    els.footStats.textContent = `${songs} unique songs (${Number(data.released_clips || 0).toLocaleString()} released · ${Number(data.unreleased_clips || 0).toLocaleString()} unreleased)`;

    if (data.last_sync_at) {
      const dt = new Date(data.last_sync_at);
      if (!Number.isNaN(dt.getTime())) {
        els.syncMeta.textContent = `Synced ${dt.toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" })}`;
      }
    }
  } catch {
    els.healthDot.className = "status-dot err";
    els.healthText.textContent = "Server offline";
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
  if (p.features?.length) lines.push(`Feat.: ${p.features.join(", ")}`);
  if (p.producers?.length) lines.push(`Prod.: ${p.producers.join(", ")}`);
  if (p.alt_names?.length) lines.push(`AKA: ${p.alt_names.join(", ")}`);
  const metaParts = [];
  if (track.era) metaParts.push(track.era);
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
    if (iconWrap) {
      iconWrap.replaceChildren(ICONS.check());
    }
    if (textSpan) textSpan.textContent = "Downloaded";
    showToast(`Saved ${filename}`, "ok");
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

function buildPreviewPlayer(track, matchTimeSec, totalDurHint) {
  const trackId = Number(track.track_id || track.id || 0);
  const audio = document.createElement("audio");
  audio.preload = "none";

  const playIcon = ICONS.play();
  const playBtn = el("button", {
    className: "preview-play",
    type: "button",
    title: "Play matched track preview",
    "aria-label": "Play matched track preview",
  }, [playIcon]);

  const seek = el("input", {
    className: "preview-seek",
    type: "range",
    min: "0",
    max: String(Math.max(1, Number(totalDurHint) || 180)),
    step: "0.1",
    value: "0",
    "aria-label": "Preview playback position",
  });

  const tick = el("span", { className: "match-tick", hidden: true });
  const seekWrap = el("div", { className: "preview-seek-wrap" }, [seek, tick]);
  const timeEl = el("span", { className: "preview-time", textContent: `0:00 / ${totalDurHint ? fmtMmss(totalDurHint) : "--:--"}` });

  const vol = el("input", {
    className: "preview-vol",
    type: "range",
    min: "0",
    max: "1",
    step: "0.02",
    value: "0.85",
    "aria-label": "Preview volume",
  });
  audio.volume = 0.85;

  let loaded = false;
  let pendingSeek = null;

  function updateTick() {
    const dur = Number.isFinite(audio.duration) && audio.duration > 0 ? audio.duration : Number(totalDurHint) || 0;
    if (matchTimeSec !== null && matchTimeSec > 0 && dur > 0) {
      const pct = Math.min(99, Math.max(1, (matchTimeSec / dur) * 100));
      tick.style.left = `${pct}%`;
      tick.title = `Matched timestamp: ${fmtMmss(matchTimeSec)}`;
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
  });

  audio.addEventListener("timeupdate", () => {
    const dur = Number.isFinite(audio.duration) && audio.duration > 0 ? audio.duration : Number(totalDurHint) || 0;
    seek.value = String(audio.currentTime || 0);
    timeEl.textContent = `${fmtMmss(audio.currentTime)} / ${dur > 0 ? fmtMmss(dur) : "--:--"}`;
  });

  audio.addEventListener("play", () => playBtn.replaceChildren(ICONS.pause()));
  audio.addEventListener("pause", () => playBtn.replaceChildren(ICONS.play()));
  audio.addEventListener("ended", () => playBtn.replaceChildren(ICONS.play()));
  audio.addEventListener("error", () => {
    playBtn.replaceChildren(ICONS.play());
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
      /* browser autoplay or decode error handled by error event */
    }
  });

  seek.addEventListener("input", () => {
    if (loaded) audio.currentTime = Number(seek.value) || 0;
  });

  vol.addEventListener("input", () => {
    audio.volume = Number(vol.value);
  });

  const footChildren = [
    el("span", {
      className: "muted",
      textContent: track.parsed?.leaked_master
        ? `Preview via ${track.parsed.leaked_master.label}`
        : "Matched tracker audio preview",
    }),
  ];

  if (matchTimeSec !== null && matchTimeSec >= 1) {
    const jumpBtn = el("button", {
      className: "chip",
      type: "button",
      textContent: `Jump to ${fmtMmss(matchTimeSec)}`,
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
    el("div", { className: "preview-controls" }, [playBtn, seekWrap, timeEl, vol]),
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
    const keepAsTab = isMatched ? idx === 0 || pct >= 10 : idx < 6;
    if (keepAsTab) primaryTabs.push({ cand, idx });
    else overflowItems.push({ cand, idx });
  });

  const labelText = isMatched
    ? `Multiple versions / candidates (${candidates.length})`
    : `Closest low-confidence candidates (${candidates.length})`;

  const headChildren = [el("span", { className: "match-switcher-label", textContent: labelText })];

  // Show dropdown when there are overflow lower-confidence candidates or 3+ total matches
  if (overflowItems.length > 0 || candidates.length >= 3) {
    const dropdown = el("select", {
      className: "match-dropdown",
      "aria-label": "Jump to any match candidate",
    });
    candidates.forEach((cand, idx) => {
      const tabShort = (cand.sheet_tab || "").toLowerCase() === "released" ? "REL" : "UNREL";
      const title = cand.parsed?.title || cand.name || "Unknown";
      const ver = cand.parsed?.version_tag ? ` [${cand.parsed.version_tag}]` : "";
      const opt = el("option", {
        value: String(idx),
        textContent: `#${idx + 1} ${title}${ver} · ${cand.era || "?"} · ${tabShort} · ${fmtPct(cand.accuracy_pct)}`,
      });
      if (idx === selectedIdx) opt.selected = true;
      dropdown.appendChild(opt);
    });
    dropdown.addEventListener("change", () => {
      onSelect(Number(dropdown.value) || 0);
    });
    headChildren.push(dropdown);
  }

  const tabsRow = el("div", { className: "match-tabs", role: "tablist", "aria-label": "Match candidates" });
  for (const { cand, idx } of primaryTabs) {
    const isRel = (cand.sheet_tab || "").toLowerCase() === "released";
    const tabTitle = cand.parsed?.title || cand.name || "Unknown";
    const ver = cand.parsed?.version_tag ? ` [${cand.parsed.version_tag}]` : "";
    const btn = el(
      "button",
      {
        type: "button",
        role: "tab",
        "aria-selected": String(idx === selectedIdx),
        className: `match-tab${idx === selectedIdx ? " on" : ""}`,
        onClick: () => onSelect(idx),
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
  }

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
  const card = el("article", { className: "result-card" });

  if (headerExtra) card.appendChild(headerExtra);

  if (candidates && candidates.length > 1 && onSelectCandidate) {
    const switcher = buildMatchSwitcher(candidates, selectedCandidateIdx, isMatched, onSelectCandidate);
    if (switcher) card.appendChild(switcher);
  }

  // Low-confidence / no-match banner when identify returned no confident match
  if (mode === "identify" && !isMatched) {
    card.appendChild(
      el("div", {
        className: "notice warn",
        style: "margin-top:0;margin-bottom:14px",
        textContent:
          "No confident match met the threshold. Showing the closest candidate below — try enabling Speed/Pitch search or Timeline mode if this is a longer recording.",
      })
    );
  }

  // Status pills
  const statusItems = [];
  if (mode === "identify" || mode === "timeline") {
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

  // Metadata lines (Artist / Feat / Prod / Alt names / Era)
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
        el("span", { textContent: "Feat.: " }),
        el("strong", { textContent: p.features.join(", ") }),
      ])
    );
  }
  if (p.producers?.length) {
    bodyChildren.push(
      el("p", { className: "result-meta-line" }, [
        el("span", { textContent: "Prod. by: " }),
        el("strong", { textContent: p.producers.join(", ") }),
      ])
    );
  }
  if (p.alt_names?.length) {
    bodyChildren.push(
      el("p", { className: "result-meta-line" }, [
        el("span", { textContent: "Alternate name(s): " }),
        el("strong", { textContent: p.alt_names.join(", ") }),
      ])
    );
  }
  if (track.era) {
    bodyChildren.push(
      el("p", { className: "result-meta-line" }, [
        el("span", { textContent: "Era: " }),
        el("strong", { textContent: track.era }),
      ])
    );
  }

  card.appendChild(
    el("div", { className: "result-top" }, [
      el("div", { className: "cover-wrap" }, [
        el("div", { className: "cover-mono cover-under", textContent: eraInitials(track.era) }),
        p.cover_url
          ? makeCoverElement(p.cover_url, track.era, "cover", "cover-mono", `${track.era || ""} cover`, true)
          : null,
      ]),
      el("div", { className: "result-body" }, bodyChildren),
    ])
  );

  // Actions: Pretty Download Button (only if direct pillowcase / imgur / 1:1 leaked master) + Open Tracker + Copy Info + Platforms
  const actionsRow = el("div", { className: "actions-row" });
  if (p.downloadable && trackId > 0) {
    const dlLabel = p.download_label || "Original File";
    const dlBtn = el("button", { className: "btn-download", type: "button" }, [
      el("span", { className: "dl-btn-icon" }, [ICONS.download()]),
      el("span", { className: "dl-btn-text", textContent: "Download Audio" }),
      el("span", { className: "btn-download-sub", textContent: dlLabel }),
    ]);
    dlBtn.addEventListener("click", () => triggerTrackDownload(trackId, dlBtn, dlLabel));
    actionsRow.appendChild(dlBtn);
  }

  const sheetHref = safeHttpUrl(track.sheet_url);
  if (sheetHref) {
    actionsRow.appendChild(
      el(
        "a",
        { className: "btn", href: sheetHref, target: "_blank", rel: "noopener noreferrer" },
        [ICONS.external(), `Open on Tracker${track.sheet_row ? ` (#${track.sheet_row})` : ""}`]
      )
    );
  }

  const copyBtn = el("button", { className: "btn", type: "button", textContent: "Copy Info" });
  copyBtn.addEventListener("click", () =>
    copyText(
      buildCopySummary(track, {
        accuracyPct: track.accuracy_pct,
        isIdentify: mode === "identify" || mode === "timeline",
      }),
      copyBtn,
      "Copy Info"
    )
  );
  actionsRow.appendChild(copyBtn);

  const actionsBlock = el("div", { className: "actions-block" }, [actionsRow]);

  // Multi-clip selector (when tracker row has multiple snippets/links)
  if (Array.isArray(p.clips) && p.clips.length > 1 && onSelectClip) {
    const clipsRow = el("div", { className: "clips-row" }, [
      el("span", { className: "clips-label", textContent: "Row clips:" }),
    ]);
    for (const clip of p.clips) {
      const isCurrent = Number(clip.track_id) === trackId;
      const durPart = clip.duration_sec ? ` · ${fmtMmss(clip.duration_sec)}` : "";
      const cBtn = el("button", {
        className: `chip${isCurrent ? " on" : ""}`,
        type: "button",
        textContent: `Clip ${clip.link_index}/${clip.link_count}${isCurrent && mode === "identify" ? " (Matched)" : ""}${durPart}`,
        onClick: () => onSelectClip(clip.track_id),
      });
      clipsRow.appendChild(cBtn);
    }
    actionsBlock.appendChild(clipsRow);
  }

  // Categorized platform link pills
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
          [ln.label || ln.platform, ICONS.external()]
        )
      );
    }
    if (linksRow.childElementCount > 0) actionsBlock.appendChild(linksRow);
  }

  card.appendChild(actionsBlock);

  // Leaked master attribution note when a Released row uses a 1:1 Unreleased master export
  if (p.leaked_master) {
    const mHref = safeHttpUrl(p.leaked_master.sheet_url);
    const lmLine = el("p", { className: "muted", style: "margin-top:8px" }, [
      `Direct download sourced from 1:1 Unreleased sheet export: `,
      mHref
        ? el("a", {
            href: mHref,
            target: "_blank",
            rel: "noopener noreferrer",
            style: "color:var(--accent-soft)",
            textContent: `${p.leaked_master.name} (Row #${p.leaked_master.sheet_row})`,
          })
        : el("strong", { textContent: p.leaked_master.name }),
    ]);
    card.appendChild(lmLine);
  }

  // Matched track preview player (only when streamable directly via pillows/imgur/1:1 master)
  if (p.streamable && trackId > 0) {
    const mTime = mode === "identify" || mode === "timeline" ? Number(track.match_time_sec) || 0 : null;
    card.appendChild(buildPreviewPlayer(track, mTime, track.duration_sec));
  }

  // 5-column Telemetry Strip (identify & timeline modes)
  if ((mode === "identify" || mode === "timeline") && responseMeta) {
    const spd = Number(responseMeta.speed_factor) || 1.0;
    const pit = Number(responseMeta.pitch_semitones) || 0.0;
    const clipOff = Number(responseMeta.clip_offset_sec) || 0.0;
    const stats = el("dl", { className: "stats" }, [
      el("div", {}, [
        el("dt", { textContent: "Accuracy" }),
        el("dd", { textContent: fmtPct(track.accuracy_pct) }),
      ]),
      el("div", {}, [
        el("dt", { textContent: "Matched At" }),
        el("dd", {}, [
          fmtMmss(track.match_time_sec),
          clipOff >= 1 ? el("small", { textContent: `clip ${fmtMmss(clipOff)}` }) : null,
        ]),
      ]),
      el("div", {}, [
        el("dt", { textContent: "Aligned Hits" }),
        el("dd", {}, [
          String(track.aligned_hits ?? 0),
          track.exact_hits !== undefined
            ? el("small", { textContent: `${track.exact_hits} exact` })
            : null,
        ]),
      ]),
      el("div", {}, [
        el("dt", { textContent: "Speed / Pitch" }),
        el("dd", { textContent: `${spd.toFixed(2)}x · ${pit > 0 ? "+" : ""}${pit.toFixed(0)}st` }),
      ]),
      el("div", {}, [
        el("dt", { textContent: "Lookup Time" }),
        el("dd", { textContent: `${Math.round(Number(responseMeta.elapsed_ms) || 0)} ms` }),
      ]),
    ]);
    card.appendChild(stats);
  } else {
    card.appendChild(el("div", { style: "margin-top:16px;border-top:1px solid var(--line-soft);padding-top:14px" }));
  }

  // Complete Tracker Metadata Grid
  const infoHeading = el("h3", { className: "section-title", textContent: "Tracker Information" });
  card.appendChild(infoHeading);

  const lengthVal = (() => {
    const parts = [];
    if (track.track_length) parts.push(track.track_length);
    if (track.duration_sec) {
      const dec = fmtMmss(track.duration_sec);
      if (!track.track_length || dec !== track.track_length) parts.push(`(${dec} indexed)`);
    }
    return parts.join(" ") || "Unknown";
  })();

  const fields = [
    ["Era", track.era || "Unknown"],
    ["Sheet & Row", `${track.sheet_tab || "Unreleased"}${track.sheet_row ? ` (#${track.sheet_row})` : ""}`],
    ["Track Type", track.track_type || "Unknown"],
    ["Available Length", track.available_length || "Unknown"],
    [isRel ? "Streaming / Quality" : "Quality", track.quality || "Unknown"],
    ["Track Length", lengthVal],
  ];

  if (track.file_date) fields.push(["File Date", track.file_date]);
  if (track.first_preview && track.first_preview !== "N/A") {
    fields.push(["First Preview", track.first_preview]);
  }
  if (track.leak_date) {
    fields.push([isRel ? "Release Date" : "Leak Date", track.leak_date]);
  }
  if (!isRel && track.og_file_leak_date && track.og_file_leak_date !== "N/A") {
    fields.push(["OG File Leak Date", track.og_file_leak_date]);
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
    fields.push(["Index Source", srcMap[track.download_source] || track.download_source]);
  }

  const grid = el("dl", { className: "song-info-grid" });
  for (const [label, value] of fields) {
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

  card.appendChild(grid);
  return card;
}

function renderIdentifyResult() {
  revokePreviewBlob();
  els.resultArea.replaceChildren();

  const res = state.activeMatchResponse;
  if (!res) {
    els.resultArea.hidden = true;
    return;
  }

  const candidates = Array.isArray(res.candidates) && res.candidates.length > 0
    ? res.candidates
    : res.best
      ? [res.best]
      : [];

  if (candidates.length === 0) {
    els.resultArea.appendChild(
      el("div", {
        className: "notice warn",
        textContent:
          "No matching track found in the index. Try a longer or clearer segment, or make sure Speed search and Pitch search are enabled.",
      })
    );
    els.resultArea.hidden = false;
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
    onSelectCandidate: (newIdx) => {
      state.selectedCandidateIdx = newIdx;
      renderIdentifyResult();
    },
    onSelectClip: (clipTrackId) => loadSpecificClipIntoIdentify(clipTrackId),
  });
  els.resultArea.appendChild(card);
  els.resultArea.hidden = false;
}

async function loadSpecificClipIntoIdentify(clipTrackId) {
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
    if (!cur) return;
    const cands = Array.isArray(cur.candidates) ? [...cur.candidates] : [];
    const active = cands[state.selectedCandidateIdx];
    if (active) {
      cands[state.selectedCandidateIdx] = {
        ...active,
        ...detail,
        aligned_hits: active.aligned_hits,
        exact_hits: active.exact_hits,
        total_hits: active.total_hits,
        match_time_sec: active.match_time_sec,
        accuracy_pct: active.accuracy_pct,
        confidence: active.confidence,
        is_confident: active.is_confident,
      };
      cur.candidates = cands;
      renderIdentifyResult();
    }
  } catch {
    showToast("Could not load selected clip details", "err");
  }
}

function renderTimelineResult() {
  revokePreviewBlob();
  els.resultArea.replaceChildren();

  const tl = state.activeTimelineResponse;
  if (!tl) {
    els.resultArea.hidden = true;
    return;
  }

  const segs = Array.isArray(tl.segments) ? tl.segments : [];
  if (segs.length === 0) {
    els.resultArea.appendChild(
      el("div", {
        className: "notice warn",
        textContent: `Scanned ${fmtMmss(tl.duration_sec)} in ${Math.round(Number(tl.elapsed_ms) || 0)} ms — no confident song segments were detected.`,
      })
    );
    els.resultArea.hidden = false;
    return;
  }

  const totalDur = Math.max(1, Number(tl.duration_sec) || segs[segs.length - 1].end_sec || 1);
  const idx = Math.max(0, Math.min(state.selectedSegmentIdx, segs.length - 1));
  state.selectedSegmentIdx = idx;

  const bar = el("div", { className: "timeline-bar", role: "group", "aria-label": "Detected timeline segments" });
  const list = el("ul", { className: "timeline-list" });

  segs.forEach((seg, i) => {
    const leftPct = Math.max(0, Math.min(100, (seg.start_sec / totalDur) * 100));
    const widthPct = Math.max(2, Math.min(100 - leftPct, ((seg.end_sec - seg.start_sec) / totalDur) * 100));
    const m = seg.match || {};
    const title = m.parsed?.title || m.name || "Unknown";

    const selectSeg = () => {
      state.selectedSegmentIdx = i;
      if (!els.localAudio.hidden) {
        els.localAudio.currentTime = Math.max(0, Number(seg.start_sec) || 0);
        els.localAudio.play().catch(() => {});
      }
      renderTimelineResult();
    };

    bar.appendChild(
      el("button", {
        type: "button",
        className: `timeline-seg-block${i === idx ? " on" : ""}`,
        style: `left:${leftPct}%;width:${widthPct}%`,
        title: `${fmtMmss(seg.start_sec)} – ${fmtMmss(seg.end_sec)}: ${title}`,
        textContent: widthPct > 12 ? title : "",
        onClick: selectSeg,
      })
    );

    list.appendChild(
      el("li", { className: `timeline-item${i === idx ? " on" : ""}`, onClick: selectSeg }, [
        el("span", { className: "timeline-ts", textContent: `${fmtMmss(seg.start_sec)} – ${fmtMmss(seg.end_sec)}` }),
        el("div", { className: "timeline-copy" }, [
          el("strong", { textContent: title }),
          el("span", {
            textContent: `${m.era || "?"} · ${m.sheet_tab || "Unreleased"} · ${fmtPct(m.accuracy_pct)}`,
          }),
        ]),
      ])
    );
  });

  const overview = el("div", { className: "panel", style: "margin-top:16px" }, [
    el("div", { className: "match-switcher-head" }, [
      el("span", {
        className: "match-switcher-label",
        textContent: `Timeline · ${segs.length} song${segs.length === 1 ? "" : "s"} found in ${fmtMmss(totalDur)}`,
      }),
      el("span", { className: "muted", textContent: `${Math.round(Number(tl.elapsed_ms) || 0)} ms` }),
    ]),
    bar,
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

  state.history.unshift({ label, type, payload, summary });
  if (state.history.length > 12) state.history.pop();
  renderHistory();
}

function renderHistory() {
  if (!state.history.length) {
    els.historyWrap.hidden = true;
    return;
  }
  els.historyCount.textContent = String(state.history.length);
  els.historyList.replaceChildren();
  for (const item of state.history) {
    els.historyList.appendChild(
      el("li", {}, [
        el(
          "button",
          {
            className: "history-item",
            type: "button",
            onClick: () => {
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
            },
          },
          [
            el("span", { className: "history-item-query", textContent: item.label }),
            el("span", { className: "history-item-result", textContent: item.summary }),
          ]
        ),
      ])
    );
  }
  els.historyWrap.hidden = false;
}

function setScanning(busy, statusText = "Decoding and fingerprinting audio...") {
  els.scanProgress.hidden = !busy;
  els.scanStatus.textContent = statusText;
  els.urlSubmit.disabled = busy;
  els.rescanBtn.disabled = busy;
}

async function runIdentifyRequest({ file = null, url = "" }) {
  const timeline = els.optTimeline.checked;
  const speed = els.optSpeed.checked;
  const pitch = els.optPitch.checked;

  els.identifyError.hidden = true;
  els.resultArea.hidden = true;
  state.activeMatchResponse = null;
  state.activeTimelineResponse = null;

  const form = new FormData();
  if (file) {
    form.append("file", file, file.name);
    state.lastFile = file;
    state.lastUrl = "";
    state.lastMode = "file";
    els.clipName.textContent = file.name;
    els.clipMeta.textContent = `${fmtBytes(file.size)} · ${timeline ? "Timeline scan" : "Single clip identify"}`;
    revokeLocalAudio();
    state.localAudioUrl = URL.createObjectURL(file);
    els.localAudio.src = state.localAudioUrl;
    els.localAudio.hidden = false;
    els.clipBar.hidden = false;
    els.rescanBtn.hidden = false;
  } else {
    form.append("url", url);
    state.lastUrl = url;
    state.lastFile = null;
    state.lastMode = "url";
    revokeLocalAudio();
    els.clipName.textContent = url;
    els.clipMeta.textContent = timeline ? "URL timeline scan" : "URL identify";
    els.clipBar.hidden = false;
    els.rescanBtn.hidden = false;
  }

  form.append("top_k", "8");
  form.append("speed_search", String(speed));
  form.append("pitch_search", String(pitch));
  form.append("timeline", String(timeline));

  setScanning(
    true,
    timeline
      ? "Scanning full recording timeline..."
      : file
        ? "Decoding and fingerprinting audio..."
        : "Fetching URL audio and fingerprinting..."
  );

  try {
    const res = await fetch("./identify", {
      method: "POST",
      headers: apiHeaders(),
      body: form,
    });
    if (res.status === 401) {
      handleUnauthorized();
      throw new Error("API key required to identify tracks.");
    }
    if (!res.ok) {
      let detail = `Server returned HTTP ${res.status}`;
      try {
        const err = await res.json();
        if (err?.detail) detail = err.detail;
      } catch {
        /* ignore */
      }
      throw new Error(detail);
    }

    const data = await res.json();
    const label = file ? file.name : url;
    if (timeline) {
      state.activeTimelineResponse = data;
      state.selectedSegmentIdx = 0;
      renderTimelineResult();
      pushHistory(label, "timeline", data);
    } else {
      state.activeMatchResponse = data;
      state.selectedCandidateIdx = 0;
      renderIdentifyResult();
      pushHistory(label, "identify", data);
    }
  } catch (err) {
    els.identifyError.textContent = err?.message || "Identification failed.";
    els.identifyError.hidden = false;
  } finally {
    setScanning(false);
  }
}

/* Search Tracker */
async function runSearch() {
  const q = els.searchInput.value.trim();
  const seq = ++state.searchSeq;
  if (!q) {
    els.searchResults.replaceChildren();
    els.searchStatus.textContent = "Type to search indexed Unreleased and Released tracker entries.";
    return;
  }
  els.searchStatus.textContent = "Searching...";
  try {
    const params = new URLSearchParams({ q, limit: "30" });
    if (state.searchTabFilter !== "all") params.set("tab", state.searchTabFilter);
    const res = await fetch(`./api/search?${params.toString()}`, { headers: apiHeaders() });
    if (seq !== state.searchSeq) return;
    if (res.status === 401) {
      handleUnauthorized();
      els.searchStatus.textContent = "API key required to search tracker.";
      return;
    }
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    const items = Array.isArray(data.results) ? data.results : [];
    els.searchResults.replaceChildren();
    if (!items.length) {
      els.searchStatus.textContent = `No indexed tracks matched "${q}".`;
      return;
    }
    els.searchStatus.textContent = `${items.length} result${items.length === 1 ? "" : "s"} for "${q}"`;

    for (const item of items) {
      const p = item.parsed || {};
      const isRel = (item.sheet_tab || "").toLowerCase() === "released";
      const subParts = [
        item.era || "Unknown era",
        p.producers?.length ? `prod. ${p.producers.join(", ")}` : null,
        item.available_length || null,
        item.quality && !["yes", "no", "released"].includes(item.quality.toLowerCase()) ? item.quality : null,
      ].filter(Boolean);

      const rowBtn = el(
        "button",
        {
          className: "search-row",
          type: "button",
          onClick: async () => {
            els.searchResults.querySelectorAll(".search-row").forEach((n) => n.classList.remove("on"));
            rowBtn.classList.add("on");
            await openSearchDetail(item.track_id || item.id);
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
          el("span", {
            className: `pill ${isRel ? "released" : "unreleased"}`,
            textContent: isRel ? "Released" : "Unreleased",
          }),
        ]
      );
      els.searchResults.appendChild(el("li", {}, [rowBtn]));
    }
  } catch (err) {
    if (seq !== state.searchSeq) return;
    els.searchStatus.textContent = `Search failed: ${err?.message || "unknown error"}`;
  }
}

async function openSearchDetail(trackId) {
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
    els.searchDetail.replaceChildren(
      renderTrackCard(detail, {
        mode: "search",
        isMatched: true,
        onSelectClip: (clipId) => openSearchDetail(clipId),
      })
    );
    els.searchDetail.hidden = false;
    els.searchDetail.scrollIntoView({ behavior: "smooth", block: "nearest" });
  } catch (err) {
    showToast(err?.message || "Could not load track details", "err");
  }
}

/* Event Bindings */
els.tabIdentify.addEventListener("click", () => switchTab("identify"));
els.tabSearch.addEventListener("click", () => switchTab("search"));

els.apiKeyBtn.addEventListener("click", () => {
  els.authBanner.hidden = !els.authBanner.hidden;
  if (!els.authBanner.hidden) els.apiKeyInput.focus();
});

els.apiKeyForm.addEventListener("submit", (e) => {
  e.preventDefault();
  state.apiKey = els.apiKeyInput.value.trim();
  if (state.apiKey) sessionStorage.setItem(SESSION_KEY_STORAGE, state.apiKey);
  else sessionStorage.removeItem(SESSION_KEY_STORAGE);
  els.authBanner.hidden = true;
  showToast("API key saved for this session", "ok");
});

els.apiKeyClear.addEventListener("click", () => {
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
    switchTab("identify");
    runIdentifyRequest({ file });
  }
  els.fileInput.value = "";
});

els.urlForm.addEventListener("submit", (e) => {
  e.preventDefault();
  const url = els.urlInput.value.trim();
  if (!url) return;
  runIdentifyRequest({ url });
});

els.rescanBtn.addEventListener("click", () => {
  if (state.lastMode === "file" && state.lastFile) {
    runIdentifyRequest({ file: state.lastFile });
  } else if (state.lastMode === "url" && state.lastUrl) {
    runIdentifyRequest({ url: state.lastUrl });
  }
});

els.clipClear.addEventListener("click", () => {
  state.lastFile = null;
  state.lastUrl = "";
  state.lastMode = null;
  state.activeMatchResponse = null;
  state.activeTimelineResponse = null;
  revokeLocalAudio();
  revokePreviewBlob();
  els.clipBar.hidden = true;
  els.rescanBtn.hidden = true;
  els.identifyError.hidden = true;
  els.resultArea.hidden = true;
  els.resultArea.replaceChildren();
});

// Window-level drag & drop
function hasFiles(e) {
  return Array.from(e.dataTransfer?.types || []).includes("Files");
}

window.addEventListener("dragenter", (e) => {
  if (!hasFiles(e)) return;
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
  const file = e.dataTransfer?.files?.[0];
  if (file) {
    switchTab("identify");
    runIdentifyRequest({ file });
  }
});

// Clipboard paste (files or URLs)
window.addEventListener("paste", (e) => {
  const tag = document.activeElement?.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA") return;
  const file = Array.from(e.clipboardData?.files || [])[0];
  if (file) {
    e.preventDefault();
    switchTab("identify");
    runIdentifyRequest({ file });
    return;
  }
  const text = (e.clipboardData?.getData("text/plain") || "").trim();
  if (/^https?:\/\/\S+$/i.test(text)) {
    e.preventDefault();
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

document.querySelectorAll(".filter-chip").forEach((chip) => {
  chip.addEventListener("click", () => {
    document.querySelectorAll(".filter-chip").forEach((c) => c.classList.remove("on"));
    chip.classList.add("on");
    state.searchTabFilter = chip.dataset.tab || "all";
    runSearch();
  });
});

// Init
if (state.apiKey) els.apiKeyInput.value = state.apiKey;
fetchHealth();
