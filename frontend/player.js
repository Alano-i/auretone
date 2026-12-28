/**
 * Auretone lossless audio player, play queue, MediaSession integration, and synced LRC lyrics engine.
 */

const LRC_TAG_RE = /\[(\d{1,3}):(\d{2})(?:\.(\d{1,3}))?\]/g;

export function fmtTime(secs) {
  const s = Number.isFinite(secs) && secs >= 0 ? Math.floor(secs) : 0;
  const m = Math.floor(s / 60);
  const r = s % 60;
  return `${m}:${r < 10 ? "0" : ""}${r}`;
}

export function fmtDurationMs(ms) {
  return fmtTime((Number(ms) || 0) / 1000);
}

export function parseLrc(text) {
  if (!text || !text.trim()) return { timed: false, lines: [] };
  const timedLines = [];
  const plainLines = [];
  for (const rawLine of text.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line) continue;
    LRC_TAG_RE.lastIndex = 0;
    const timestamps = [];
    let match;
    while ((match = LRC_TAG_RE.exec(line)) !== null) {
      const min = parseInt(match[1], 10);
      const sec = parseInt(match[2], 10);
      const fracStr = match[3] || "0";
      const frac = parseInt(fracStr.padEnd(3, "0").slice(0, 3), 10) / 1000;
      timestamps.push(min * 60 + sec + frac);
    }
    const content = line.replace(LRC_TAG_RE, "").trim();
    if (!content) continue;
    if (timestamps.length) {
      for (const ts of timestamps) timedLines.push({ time: ts, text: content });
    } else if (!/^\[[a-zA-Z]+:.*\]$/.test(line)) {
      plainLines.push({ time: null, text: content });
    }
  }
  if (timedLines.length) {
    timedLines.sort((a, b) => a.time - b.time);
    return { timed: true, lines: timedLines };
  }
  return { timed: false, lines: plainLines };
}

export class AuretonePlayer {
  constructor({ apiFetch, onStateChange, isFavorite, onToggleFavorite }) {
    this.apiFetch = apiFetch;
    this.onStateChange = onStateChange || (() => {});
    this.isFavorite = isFavorite || (() => false);
    this.onToggleFavorite = onToggleFavorite || (() => {});

    this.audio = document.getElementById("audioEl");
    this.queue = [];
    this.index = -1;
    this.shuffle = false;
    this.repeat = "all"; // all | one | off
    this.currentTrack = null;
    this.isPreview = false;
    this.lyricsData = { timed: false, lines: [] };
    this.activeLyricIdx = -1;
    this.seeking = false;

    this._bindDom();
    this._bindAudio();
  }

  _el(id) { return document.getElementById(id); }

  _bindDom() {
    this._el("btnPlayPause").addEventListener("click", () => this.togglePlay());
    this._el("btnPrev").addEventListener("click", () => this.prev());
    this._el("btnNext").addEventListener("click", () => this.next());
    this._el("btnShuffle").addEventListener("click", () => {
      this.shuffle = !this.shuffle;
      this._el("btnShuffle").classList.toggle("active", this.shuffle);
    });
    this._el("btnRepeat").addEventListener("click", () => {
      this.repeat = this.repeat === "all" ? "one" : (this.repeat === "one" ? "off" : "all");
      const btn = this._el("btnRepeat");
      btn.classList.toggle("active", this.repeat !== "off");
      btn.textContent = this.repeat === "one" ? "↻1" : "↻";
    });
    this._el("btnRepeat").classList.add("active");

    const seek = this._el("seekBar");
    seek.addEventListener("input", () => {
      this.seeking = true;
      if (this.audio.duration) {
        this._el("timeCur").textContent = fmtTime((seek.value / 1000) * this.audio.duration);
      }
    });
    seek.addEventListener("change", () => {
      if (this.audio.duration) {
        this.audio.currentTime = (seek.value / 1000) * this.audio.duration;
      }
      this.seeking = false;
    });

    const vol = this._el("volumeBar");
    this.audio.volume = Number(vol.value) / 100;
    vol.addEventListener("input", () => { this.audio.volume = Number(vol.value) / 100; });

    this._el("playerFavBtn").addEventListener("click", () => {
      if (this.currentTrack && !this.isPreview) {
        this.onToggleFavorite(this.currentTrack.id);
      }
    });

    this._el("btnLyrics").addEventListener("click", () => this.toggleLyricsOverlay());
    this._el("lyricsCloseBtn").addEventListener("click", () => this.toggleLyricsOverlay(false));
    this._el("btnQueue").addEventListener("click", () => this.toggleQueueDrawer());
    this._el("queueCloseBtn").addEventListener("click", () => this.toggleQueueDrawer(false));

    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") {
        this.toggleLyricsOverlay(false);
        this.toggleQueueDrawer(false);
      }
    });
  }

  _bindAudio() {
    this.audio.addEventListener("play", () => {
      this._el("btnPlayPause").textContent = "⏸";
      this.onStateChange();
    });
    this.audio.addEventListener("pause", () => {
      this._el("btnPlayPause").textContent = "▶";
      this.onStateChange();
    });
    this.audio.addEventListener("ended", () => {
      if (this.isPreview) return;
      if (this.repeat === "one") {
        this.audio.currentTime = 0;
        this.audio.play().catch(() => {});
      } else {
        this.next(true);
      }
    });
    this.audio.addEventListener("timeupdate", () => {
      const cur = this.audio.currentTime || 0;
      const dur = this.audio.duration || 0;
      if (!this.seeking) {
        this._el("timeCur").textContent = fmtTime(cur);
        this._el("timeDur").textContent = fmtTime(dur);
        this._el("seekBar").value = dur > 0 ? String(Math.round((cur / dur) * 1000)) : "0";
      }
      this._syncActiveLyric(cur);
    });
  }

  playList(tracks, startIndex = 0) {
    if (!tracks || !tracks.length) return;
    this.queue = tracks.slice();
    this.index = Math.max(0, Math.min(startIndex, tracks.length - 1));
    this.isPreview = false;
    this._loadCurrent();
  }

  playPreview(previewUrl, meta) {
    if (!previewUrl) return;
    this.isPreview = true;
    this.currentTrack = {
      id: "preview",
      title: meta.title || "试听片段",
      artist: meta.artist || "Apple Music",
      album: meta.album || "",
      cover_url: meta.cover_url || "",
      quality_tier: "PREVIEW",
    };
    this.audio.src = previewUrl;
    this.audio.play().catch(() => {});
    this._renderNowPlaying();
    this.lyricsData = { timed: false, lines: [] };
    this._renderLyrics();
  }

  async _loadCurrent() {
    const track = this.queue[this.index];
    if (!track) return;
    this.currentTrack = track;
    this.audio.src = `/api/stream/${encodeURIComponent(track.id)}`;
    this.audio.play().catch(() => {});
    this._renderNowPlaying();
    this._renderQueueDrawer();
    this._updateMediaSession(track);
    this.onStateChange();

    // Record per-user play history asynchronously
    this.apiFetch(`/api/me/history/${encodeURIComponent(track.id)}`, { method: "POST" }).catch(() => {});

    // Load synced or embedded lyrics
    this.lyricsData = { timed: false, lines: [] };
    this.activeLyricIdx = -1;
    this._renderLyrics();
    try {
      const res = await this.apiFetch(`/api/library/tracks/${encodeURIComponent(track.id)}/lyrics`);
      if (this.currentTrack && this.currentTrack.id === track.id) {
        this.lyricsData = parseLrc(res.lyrics || "");
        this._renderLyrics();
      }
    } catch (_) {
      // ignore lyrics error
    }
  }

  togglePlay() {
    if (!this.audio.src) return;
    if (this.audio.paused) this.audio.play().catch(() => {});
    else this.audio.pause();
  }

  prev() {
    if (!this.queue.length || this.isPreview) return;
    if (this.audio.currentTime > 4) {
      this.audio.currentTime = 0;
      return;
    }
    this.index = (this.index - 1 + this.queue.length) % this.queue.length;
    this._loadCurrent();
  }

  next(auto = false) {
    if (!this.queue.length || this.isPreview) return;
    if (this.shuffle && this.queue.length > 1) {
      let nextIdx = this.index;
      while (nextIdx === this.index) nextIdx = Math.floor(Math.random() * this.queue.length);
      this.index = nextIdx;
      this._loadCurrent();
      return;
    }
    if (this.index + 1 < this.queue.length) {
      this.index += 1;
      this._loadCurrent();
    } else if (this.repeat === "all" || !auto) {
      this.index = 0;
      this._loadCurrent();
    }
  }

  refreshFavoriteUI() {
    const btn = this._el("playerFavBtn");
    if (!this.currentTrack || this.isPreview) {
      btn.disabled = true;
      btn.textContent = "♡";
      btn.classList.remove("loved");
      return;
    }
    btn.disabled = false;
    const loved = this.isFavorite(this.currentTrack.id);
    btn.textContent = loved ? "♥" : "♡";
    btn.classList.toggle("loved", loved);
  }

  _qualityLabel(track) {
    if (!track) return { text: "", cls: "" };
    if (track.quality_tier === "PREVIEW") return { text: "30s 试听", cls: "lossless" };
    if (track.quality_tier === "HIRES") {
      const sr = track.sample_rate ? `${(track.sample_rate / 1000).toFixed(track.sample_rate % 1000 ? 1 : 0)}kHz` : "";
      const bd = track.bit_depth ? `${track.bit_depth}bit` : "";
      return { text: `Hi-Res ${[bd, sr].filter(Boolean).join("/")}`.trim(), cls: "hires" };
    }
    if (track.quality_tier === "LOSSLESS") return { text: "无损 FLAC", cls: "lossless" };
    return { text: (track.codec || "").toUpperCase(), cls: "lossless" };
  }

  _renderNowPlaying() {
    const t = this.currentTrack;
    if (!t) return;
    this._el("playerTitle").textContent = t.title || "未知曲目";
    this._el("playerArtist").textContent = [t.artist, t.album].filter(Boolean).join(" · ");

    const cov = this._el("playerCover");
    const bigCov = this._el("lyricsCoverBig");
    const backdrop = this._el("lyricsBackdrop");
    if (t.cover_url) {
      cov.innerHTML = `<img src="${t.cover_url}" alt="" />`;
      bigCov.innerHTML = `<img src="${t.cover_url}" alt="" />`;
      backdrop.style.backgroundImage = `url("${t.cover_url}")`;
    } else {
      cov.textContent = "♫";
      bigCov.textContent = "♫";
      backdrop.style.backgroundImage = "none";
    }

    const q = this._qualityLabel(t);
    const badge = this._el("playerBadge");
    if (q.text) {
      badge.textContent = q.text;
      badge.className = `quality-badge ${q.cls}`;
    } else {
      badge.className = "quality-badge hidden";
    }

    this._el("lyricsTrackTitle").textContent = t.title || "—";
    this._el("lyricsTrackArtist").textContent = [t.artist, t.album].filter(Boolean).join(" · ");
    const bRow = this._el("lyricsBadgeRow");
    bRow.innerHTML = "";
    if (q.text) {
      const span = document.createElement("span");
      span.className = `pill ${q.cls}`;
      span.textContent = q.text;
      bRow.appendChild(span);
    }
    if (t.source_storefront) {
      const sf = document.createElement("span");
      sf.className = "pill neutral";
      sf.textContent = `Apple Music · ${t.source_storefront}`;
      bRow.appendChild(sf);
    }
    this.refreshFavoriteUI();
  }

  _renderLyrics() {
    const box = this._el("lyricsScroll");
    box.innerHTML = "";
    if (!this.lyricsData.lines.length) {
      const empty = document.createElement("div");
      empty.className = "lyrics-empty";
      empty.textContent = "当前曲目暂无同步歌词";
      box.appendChild(empty);
      return;
    }
    this.lyricsData.lines.forEach((line, idx) => {
      const div = document.createElement("div");
      div.className = "lyric-line";
      div.dataset.idx = String(idx);
      div.textContent = line.text;
      if (line.time !== null) {
        div.addEventListener("click", () => {
          this.audio.currentTime = line.time;
          if (this.audio.paused) this.audio.play().catch(() => {});
        });
      }
      box.appendChild(div);
    });
  }

  _syncActiveLyric(curSecs) {
    if (!this.lyricsData.timed || !this.lyricsData.lines.length) return;
    let idx = -1;
    for (let i = 0; i < this.lyricsData.lines.length; i += 1) {
      if (this.lyricsData.lines[i].time <= curSecs + 0.15) idx = i;
      else break;
    }
    if (idx === this.activeLyricIdx) return;
    this.activeLyricIdx = idx;
    const box = this._el("lyricsScroll");
    const nodes = box.querySelectorAll(".lyric-line");
    nodes.forEach((n, i) => n.classList.toggle("active", i === idx));
    if (idx >= 0 && nodes[idx] && !this._el("lyricsOverlay").classList.contains("hidden")) {
      nodes[idx].scrollIntoView({ behavior: "smooth", block: "center" });
    }
  }

  toggleLyricsOverlay(force) {
    const el = this._el("lyricsOverlay");
    const show = typeof force === "boolean" ? force : el.classList.contains("hidden");
    el.classList.toggle("hidden", !show);
    this._el("btnLyrics").classList.toggle("active", show);
  }

  toggleQueueDrawer(force) {
    const el = this._el("queueDrawer");
    const show = typeof force === "boolean" ? force : el.classList.contains("hidden");
    el.classList.toggle("hidden", !show);
    this._el("btnQueue").classList.toggle("active", show);
    if (show) this._renderQueueDrawer();
  }

  _renderQueueDrawer() {
    const box = this._el("queueList");
    box.innerHTML = "";
    if (!this.queue.length) {
      box.innerHTML = `<div class="empty-state">播放队列为空</div>`;
      return;
    }
    this.queue.forEach((t, i) => {
      const row = document.createElement("div");
      row.className = "row-item" + (i === this.index ? " playing" : "");
      row.style.cursor = "pointer";
      row.innerHTML = `
        <div class="row-item-main">
          <div class="row-item-title">${escapeHtml(t.title)}</div>
          <div class="row-item-sub">${escapeHtml(t.artist)}</div>
        </div>
        <span class="tr-dur">${fmtDurationMs(t.duration_ms)}</span>
      `;
      row.addEventListener("click", () => {
        this.index = i;
        this.isPreview = false;
        this._loadCurrent();
      });
      box.appendChild(row);
    });
  }

  _updateMediaSession(track) {
    if (!("mediaSession" in navigator)) return;
    try {
      navigator.mediaSession.metadata = new MediaMetadata({
        title: track.title || "",
        artist: track.artist || "",
        album: track.album || "",
        artwork: track.cover_url ? [{ src: track.cover_url, sizes: "600x600", type: "image/jpeg" }] : [],
      });
      navigator.mediaSession.setActionHandler("play", () => this.audio.play().catch(() => {}));
      navigator.mediaSession.setActionHandler("pause", () => this.audio.pause());
      navigator.mediaSession.setActionHandler("previoustrack", () => this.prev());
      navigator.mediaSession.setActionHandler("nexttrack", () => this.next());
    } catch (_) {}
  }
}

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}
