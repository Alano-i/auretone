/**
 * Auretone lossless audio player, play queue, MediaSession integration, and synced LRC lyrics engine.
 */

const LRC_TAG_RE = /\[(\d{1,3}):(\d{2})(?:\.(\d{1,3}))?\]/g;

/** Safari plays the ALAC originals of songs that are still being archived; Chrome and Firefox need them as FLAC. */
const CAN_PLAY_ALAC = Boolean(document.createElement("audio").canPlayType('audio/mp4; codecs="alac"'));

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
  constructor({ apiFetch, onStateChange, isFavorite, onToggleFavorite, onAutoplayBlocked }) {
    this.apiFetch = apiFetch;
    this.onStateChange = onStateChange || (() => {});
    this.isFavorite = isFavorite || (() => false);
    this.onToggleFavorite = onToggleFavorite || (() => {});
    this.onAutoplayBlocked = onAutoplayBlocked || (() => {});

    this.audio = document.getElementById("audioEl");
    this.queue = [];
    this.index = -1;
    this.shuffle = false;
    this.repeat = "all"; // all | one | off
    this.currentTrack = null;
    this.listRequests = 0; // how often the user chose something to play
    this.lyricsData = { timed: false, lines: [] };
    this.activeLyricIdx = -1;
    this.seeking = false;
    this.pendingSeek = null; // wanted position in a song that cannot be seeked until it is archived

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
      const dur = this._duration();
      if (dur) this._el("timeCur").textContent = fmtTime((seek.value / 1000) * dur);
    });
    seek.addEventListener("change", () => {
      const dur = this._duration();
      if (dur) this.seekTo((seek.value / 1000) * dur);
      this.seeking = false;
    });

    const vol = this._el("volumeBar");
    this.audio.volume = Number(vol.value) / 100;
    vol.addEventListener("input", () => { this.audio.volume = Number(vol.value) / 100; });

    this._el("playerFavBtn").addEventListener("click", () => {
      if (this.currentTrack) {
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
      if (this.repeat === "one") {
        if (Number.isFinite(this.audio.duration)) {
          this.audio.currentTime = 0;
          this.audio.play().catch(() => {});
        } else {
          this._loadCurrent();
        }
      } else {
        this.next(true);
      }
    });
    this.audio.addEventListener("timeupdate", () => {
      const cur = this.audio.currentTime || 0;
      const dur = this._duration();
      if (!this.seeking) {
        this._el("timeCur").textContent = fmtTime(cur);
        this._el("timeDur").textContent = fmtTime(dur);
        this._el("seekBar").value = dur > 0 ? String(Math.round((cur / dur) * 1000)) : "0";
      }
      this._syncActiveLyric(cur);
    });
  }

  /** Length in seconds. A song transcoded on the fly does not tell its own, but the server knows it. */
  _duration() {
    if (Number.isFinite(this.audio.duration)) return this.audio.duration;
    return this.audio.src && this.currentTrack ? (this.currentTrack.duration_ms || 0) / 1000 : 0;
  }

  seekTo(secs) {
    const track = this.currentTrack;
    if (!track) return;
    if (Number.isFinite(this.audio.duration)) {
      this.audio.currentTime = secs;
    } else if (track.archiving) {
      this.pendingSeek = secs; // done by adoptTrack() a moment later
    } else if (!track.stream_url) {
      const resume = !this.audio.paused;
      this.audio.src = this._sourceUrl(track);
      this.audio.currentTime = secs; // becomes the initial position
      if (resume) this.audio.play().catch(() => {});
    }
  }

  _sourceUrl(track) {
    const params = new URLSearchParams({ context: track.play_context || "playlist" });
    if (track.stream_url && !CAN_PLAY_ALAC) params.set("transcode", "flac");
    return `${track.stream_url || `/api/stream/${encodeURIComponent(track.id)}`}?${params}`;
  }

  /** A song that was played while being archived is in the library now. The running playback goes on undisturbed. */
  adoptTrack(track, libraryTrack) {
    Object.assign(track, libraryTrack, { stream_url: "", archiving: false });
    if (this.currentTrack !== track) return;
    this._renderNowPlaying();
    this._renderQueueDrawer();
    this._updateMediaSession(track);
    this.onStateChange();
    this._trackDetails(track);
    if (this.pendingSeek !== null) this.seekTo(this.pendingSeek);
    this.pendingSeek = null;
  }

  /** `context` is "album" when playing from an album page, which the server may take as a reason to complete the album. */
  playList(tracks, startIndex = 0, context = "playlist") {
    if (!tracks || !tracks.length) return;
    this.queue = tracks.map((t) => ({ ...t, play_context: context }));
    this.index = Math.max(0, Math.min(startIndex, tracks.length - 1));
    this.listRequests += 1;
    this._loadCurrent();
  }

  /** Play one track right away and keep the rest of the queue after it. */
  playNow(track) {
    const known = this.queue.findIndex((t) => t.id === track.id);
    if (known >= 0) {
      this.queue[known] = track;
      this.index = known;
    } else {
      this.index += 1;
      this.queue.splice(this.index, 0, track);
    }
    this.listRequests += 1;
    this._loadCurrent();
  }

  /** Remove a deleted track from the queue; advance or stop cleanly if it is currently playing. */
  removeTrack(trackId) {
    if (!trackId) return;
    const wasCurrent = Boolean(this.currentTrack && this.currentTrack.id === trackId);
    const wasPlaying = !this.audio.paused;
    for (let i = this.queue.length - 1; i >= 0; i -= 1) {
      if (this.queue[i].id === trackId) {
        this.queue.splice(i, 1);
        if (i < this.index) this.index -= 1;
      }
    }
    if (wasCurrent) {
      if (this.queue.length > 0) {
        if (this.index < 0 || this.index >= this.queue.length) this.index = 0;
        this._loadCurrent();
        if (!wasPlaying) this.audio.pause();
      } else {
        this.audio.pause();
        this.audio.removeAttribute("src");
        this.audio.load();
        this.currentTrack = null;
        this.index = -1;
        this.lyricsData = { timed: false, lines: [] };
        this.activeLyricIdx = -1;
        this._renderNowPlaying();
        this._renderLyrics();
        this._renderQueueDrawer();
        this.onStateChange();
      }
    } else {
      this._renderQueueDrawer();
    }
  }

  async _loadCurrent() {
    const track = this.queue[this.index];
    if (!track) return;
    this.currentTrack = track;
    this.pendingSeek = null;
    this.audio.src = this._sourceUrl(track);
    this.audio.play().catch((err) => { if (err.name === "NotAllowedError") this.onAutoplayBlocked(); });
    this._renderNowPlaying();
    this._renderQueueDrawer();
    this._updateMediaSession(track);
    this.onStateChange();

    this.lyricsData = { timed: false, lines: [] };
    this.activeLyricIdx = -1;
    this._renderLyrics();
    if (!track.stream_url) await this._trackDetails(track); // otherwise adoptTrack() does it
  }

  /** What needs the song to be in the library: play history and lyrics. */
  async _trackDetails(track) {
    // Record per-user play history asynchronously
    this.apiFetch(`/api/me/history/${encodeURIComponent(track.id)}`, { method: "POST" }).catch(() => {});

    // Load synced or embedded lyrics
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
    if (!this.queue.length) return;
    if (this.audio.currentTime > 4) {
      this.seekTo(0);
      return;
    }
    this.index = (this.index - 1 + this.queue.length) % this.queue.length;
    this._loadCurrent();
  }

  next(auto = false) {
    if (!this.queue.length) return;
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
    if (!this.currentTrack) {
      btn.disabled = true;
      btn.textContent = "♡";
      btn.classList.remove("loved");
      return;
    }
    btn.disabled = Boolean(this.currentTrack.stream_url); // favorites need a library track
    const loved = this.isFavorite(this.currentTrack.id);
    btn.textContent = loved ? "♥" : "♡";
    btn.classList.toggle("loved", loved);
  }

  _qualityLabel(track) {
    if (!track) return { text: "", cls: "" };
    if (track.quality_tier === "HIRES") {
      const sr = track.sample_rate ? `${(track.sample_rate / 1000).toFixed(track.sample_rate % 1000 ? 1 : 0)}kHz` : "";
      const bd = track.bit_depth ? `${track.bit_depth}bit` : "";
      return { text: `Hi-Res ${[bd, sr].filter(Boolean).join("/")}`.trim(), cls: "hires" };
    }
    if (track.quality_tier === "LOSSLESS") return { text: `无损 ${(track.codec || "FLAC").toUpperCase()}`, cls: "lossless" };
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
          this.seekTo(line.time);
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
        this.listRequests += 1;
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
