/**
 * Auretone lossless audio player, play queue, MediaSession integration, and synced LRC lyrics engine.
 */

const LRC_TAG_RE = /\[(\d{1,3}):(\d{2})(?:\.(\d{1,3}))?\]/g;

/** Safari plays the ALAC originals of songs that are still being archived; Chrome and Firefox need them as FLAC. */
const CAN_PLAY_ALAC = Boolean(document.createElement("audio").canPlayType('audio/mp4; codecs="alac"'));

const PLAYER_SVGS = {
  play: '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><polygon points="6 4 20 12 6 20 6 4"/></svg>',
  pause: '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><rect x="6" y="4" width="4" height="16" rx="1.2"/><rect x="14" y="4" width="4" height="16" rx="1.2"/></svg>',
  next: '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><polygon points="5 4 15 12 5 20 5 4"/><rect x="17" y="5" width="2.4" height="14" rx="1"/></svg>',
  prev: '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><polygon points="19 4 9 12 19 20 19 4"/><rect x="4.6" y="5" width="2.4" height="14" rx="1"/></svg>',
  shuffle: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="16 3 21 3 21 8"/><line x1="4" y1="20" x2="21" y2="3"/><polyline points="21 16 21 21 16 21"/><line x1="15" y1="15" x2="21" y2="21"/><line x1="4" y1="4" x2="9" y2="9"/></svg>',
  repeat: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="17 1 21 5 17 9"/><path d="M3 11V9a4 4 0 0 1 4-4h14"/><polyline points="7 23 3 19 7 15"/><path d="M21 13v2a4 4 0 0 1-4 4H3"/></svg>',
};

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
    this.mobileSeeking = false;
    this.mobileSheetOpen = false;
    this.mobileSheetMode = "cover"; // cover | lyrics | queue
    this._sheetCloseTimer = null;
    this.pendingSeek = null; // wanted position in a song that cannot be seeked until it is archived

    this._bindDom();
    this._bindMobileDom();
    this._bindAudio();
  }

  _el(id) { return document.getElementById(id); }

  _bindDom() {
    this._el("btnPlayPause").addEventListener("click", () => this.togglePlay());
    this._el("btnPrev").addEventListener("click", () => this.prev());
    this._el("btnNext").addEventListener("click", () => this.next());
    this._el("btnShuffle").addEventListener("click", () => this.toggleShuffle());
    this._el("btnRepeat").addEventListener("click", () => this.cycleRepeat());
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
        this.closeMobilePlayerSheet();
      }
    });
  }

  toggleShuffle() {
    this.shuffle = !this.shuffle;
    this._el("btnShuffle").classList.toggle("active", this.shuffle);
    const mBtn = this._el("mpsBtnShuffle");
    if (mBtn) mBtn.classList.toggle("active", this.shuffle);
  }

  cycleRepeat() {
    this.repeat = this.repeat === "all" ? "one" : (this.repeat === "one" ? "off" : "all");
    const btn = this._el("btnRepeat");
    btn.classList.toggle("active", this.repeat !== "off");
    btn.textContent = this.repeat === "one" ? "↻1" : "↻";
    const mBtn = this._el("mpsBtnRepeat");
    if (mBtn) {
      mBtn.classList.toggle("active", this.repeat !== "off");
      mBtn.innerHTML = this.repeat === "one" ? "↻1" : PLAYER_SVGS.repeat;
    }
  }

  _syncPlayButtons() {
    const paused = !this.audio.src || this.audio.paused;
    this._el("btnPlayPause").textContent = paused ? "▶" : "⏸";
    const miniPlay = this._el("mMiniPlayBtn");
    const miniNext = this._el("mMiniNextBtn");
    const bigPlay = this._el("mpsBtnPlay");
    const sheet = this._el("mobilePlayerSheet");
    const hasTrack = Boolean(this.currentTrack);
    if (miniPlay) {
      miniPlay.innerHTML = paused ? PLAYER_SVGS.play : PLAYER_SVGS.pause;
      miniPlay.disabled = !hasTrack;
    }
    if (miniNext) miniNext.disabled = !this.queue.length;
    if (bigPlay) bigPlay.innerHTML = paused ? PLAYER_SVGS.play : PLAYER_SVGS.pause;
    if (sheet) sheet.classList.toggle("is-paused", paused);
  }

  _bindMobileDom() {
    const miniPlay = this._el("mMiniPlayBtn");
    if (!miniPlay) return;

    // Seed static transport vector icons
    miniPlay.innerHTML = PLAYER_SVGS.play;
    this._el("mMiniNextBtn").innerHTML = PLAYER_SVGS.next;
    this._el("mpsBtnShuffle").innerHTML = PLAYER_SVGS.shuffle;
    this._el("mpsBtnPrev").innerHTML = PLAYER_SVGS.prev;
    this._el("mpsBtnPlay").innerHTML = PLAYER_SVGS.play;
    this._el("mpsBtnNext").innerHTML = PLAYER_SVGS.next;
    this._el("mpsBtnRepeat").innerHTML = PLAYER_SVGS.repeat;

    this._el("mMiniOpenBtn").addEventListener("click", () => this.openMobilePlayerSheet("cover"));
    this._el("mMiniLyricsBtn").addEventListener("click", () => this.openMobilePlayerSheet("lyrics"));
    miniPlay.addEventListener("click", () => this.togglePlay());
    this._el("mMiniNextBtn").addEventListener("click", () => this.next());

    this._el("mpsCloseBtn").addEventListener("click", () => this.closeMobilePlayerSheet());
    this._el("mpsBtnPlay").addEventListener("click", () => this.togglePlay());
    this._el("mpsBtnPrev").addEventListener("click", () => this.prev());
    this._el("mpsBtnNext").addEventListener("click", () => this.next());
    this._el("mpsBtnShuffle").addEventListener("click", () => this.toggleShuffle());
    this._el("mpsBtnRepeat").addEventListener("click", () => this.cycleRepeat());

    const toggleFav = () => {
      if (this.currentTrack && !this.currentTrack.stream_url) {
        this.onToggleFavorite(this.currentTrack.id);
      }
    };
    this._el("mpsFavBtn").addEventListener("click", toggleFav);
    this._el("mpsCompactFavBtn").addEventListener("click", toggleFav);

    const mSeek = this._el("mpsSeekBar");
    mSeek.addEventListener("input", () => {
      this.mobileSeeking = true;
      const dur = this._duration();
      if (dur) this._el("mpsTimeCur").textContent = fmtTime((mSeek.value / 1000) * dur);
    });
    mSeek.addEventListener("change", () => {
      const dur = this._duration();
      if (dur) this.seekTo((mSeek.value / 1000) * dur);
      this.mobileSeeking = false;
    });

    const sheet = this._el("mobilePlayerSheet");
    sheet.querySelectorAll("[data-mps-mode]").forEach((btn) => {
      btn.addEventListener("click", () => this.setMobilePlayerMode(btn.dataset.mpsMode));
    });

    // Interactive pull-down gesture on grabber bar and cover stage
    let startY = 0;
    let deltaY = 0;
    let dragging = false;
    let startTs = 0;
    const canStartDrag = (target) =>
      Boolean(target.closest("#mpsGrabberZone") || (this.mobileSheetMode === "cover" && target.closest("#mpsStageCover")));

    sheet.addEventListener("touchstart", (ev) => {
      if (!this.mobileSheetOpen || ev.touches.length !== 1 || !canStartDrag(ev.target)) return;
      startY = ev.touches[0].clientY;
      deltaY = 0;
      startTs = performance.now();
      dragging = true;
      sheet.style.transition = "none";
    }, { passive: true });

    sheet.addEventListener("touchmove", (ev) => {
      if (!dragging || ev.touches.length !== 1) return;
      const dy = ev.touches[0].clientY - startY;
      deltaY = Math.max(0, dy);
      sheet.style.transform = deltaY > 0 ? `translateY(${deltaY.toFixed(1)}px)` : "";
    }, { passive: true });

    const finishDrag = () => {
      if (!dragging) return;
      dragging = false;
      sheet.style.transition = "";
      sheet.style.transform = "";
      const elapsed = Math.max(1, performance.now() - startTs);
      const velocity = deltaY / elapsed; // px per ms
      if (deltaY > 96 || (deltaY > 36 && velocity > 0.55)) {
        this.closeMobilePlayerSheet();
      }
    };
    sheet.addEventListener("touchend", finishDrag);
    sheet.addEventListener("touchcancel", finishDrag);
    this._syncPlayButtons();
  }

  openMobilePlayerSheet(mode = "cover") {
    const sheet = this._el("mobilePlayerSheet");
    if (!sheet) return;
    if (this._sheetCloseTimer) {
      clearTimeout(this._sheetCloseTimer);
      this._sheetCloseTimer = null;
    }
    this.setMobilePlayerMode(mode);
    this.mobileSheetOpen = true;
    sheet.classList.remove("hidden");
    requestAnimationFrame(() => sheet.classList.add("is-open"));
  }

  closeMobilePlayerSheet() {
    const sheet = this._el("mobilePlayerSheet");
    if (!sheet || !this.mobileSheetOpen) return;
    this.mobileSheetOpen = false;
    sheet.classList.remove("is-open");
    if (this._sheetCloseTimer) clearTimeout(this._sheetCloseTimer);
    this._sheetCloseTimer = setTimeout(() => {
      if (!this.mobileSheetOpen) sheet.classList.add("hidden");
      this._sheetCloseTimer = null;
    }, 430);
  }

  setMobilePlayerMode(mode) {
    const next = mode === "lyrics" || mode === "queue" ? mode : "cover";
    this.mobileSheetMode = next;
    const sheet = this._el("mobilePlayerSheet");
    if (!sheet) return;
    this._el("mpsStageCover").classList.toggle("hidden", next !== "cover");
    this._el("mpsMetaBar").classList.toggle("hidden", next !== "cover");
    this._el("mpsCompactHead").classList.toggle("hidden", next === "cover");
    this._el("mpsStageLyrics").classList.toggle("hidden", next !== "lyrics");
    this._el("mpsStageQueue").classList.toggle("hidden", next !== "queue");
    sheet.querySelectorAll("[data-mps-mode]").forEach((btn) => {
      const active = btn.dataset.mpsMode === next;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", String(active));
    });
    if (next === "queue") {
      this._renderQueueDrawer();
    } else if (next === "lyrics" && this.activeLyricIdx >= 0) {
      const mBox = this._el("mpsLyricsScroll");
      const line = mBox && mBox.querySelectorAll(".lyric-line")[this.activeLyricIdx];
      if (line) requestAnimationFrame(() => line.scrollIntoView({ behavior: "smooth", block: "center" }));
    }
  }

  _bindAudio() {
    this.audio.addEventListener("play", () => {
      this._syncPlayButtons();
      this.onStateChange();
    });
    this.audio.addEventListener("pause", () => {
      this._syncPlayButtons();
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
      const ratio = dur > 0 ? Math.min(1, Math.max(0, cur / dur)) : 0;
      if (!this.seeking) {
        this._el("timeCur").textContent = fmtTime(cur);
        this._el("timeDur").textContent = fmtTime(dur);
        this._el("seekBar").value = String(Math.round(ratio * 1000));
      }
      if (!this.mobileSeeking) {
        const mCur = this._el("mpsTimeCur");
        const mDur = this._el("mpsTimeDur");
        const mSeek = this._el("mpsSeekBar");
        if (mCur) mCur.textContent = fmtTime(cur);
        if (mDur) mDur.textContent = fmtTime(dur);
        if (mSeek) mSeek.value = String(Math.round(ratio * 1000));
      }
      const miniFill = this._el("mMiniProgress");
      if (miniFill) miniFill.style.width = `${(ratio * 100).toFixed(2)}%`;
      const miniSub = this._el("mMiniSub");
      if (miniSub && this.currentTrack) {
        const artistName = this.currentTrack.artist || "未知艺人";
        const timeStr = dur > 0 ? `${fmtTime(cur)} / ${fmtTime(dur)}` : fmtTime(cur);
        miniSub.textContent = `${artistName} · ${timeStr}`;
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

  /** Schedule one track to play right after the current track. */
  playNext(track) {
    if (!track) return;
    if (!this.currentTrack || !this.queue.length) {
      this.playNow(track);
      return;
    }
    for (let i = this.queue.length - 1; i > this.index; i -= 1) {
      if (this.queue[i].id === track.id) this.queue.splice(i, 1);
    }
    this.queue.splice(this.index + 1, 0, { ...track, up_next: true });
    this._renderQueueDrawer();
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
    for (let i = 0; i <= this.index; i += 1) this.queue[i].up_next = false; // played, or skipped by jumping past it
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
      let nextIdx = this.queue.findIndex((t) => t.up_next); // asked for, so not left to chance
      if (nextIdx < 0) nextIdx = this.index;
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
    const buttons = [this._el("playerFavBtn"), this._el("mpsFavBtn"), this._el("mpsCompactFavBtn")].filter(Boolean);
    if (!this.currentTrack) {
      buttons.forEach((b) => {
        b.disabled = true;
        b.textContent = "♡";
        b.classList.remove("loved");
      });
      return;
    }
    const disabled = Boolean(this.currentTrack.stream_url); // favorites need a library track
    const loved = this.isFavorite(this.currentTrack.id);
    buttons.forEach((b) => {
      b.disabled = disabled;
      b.textContent = loved ? "♥" : "♡";
      b.classList.toggle("loved", loved);
    });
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
    this._syncPlayButtons();
    if (!t) {
      this._el("playerTitle").textContent = "未播放曲目";
      this._el("playerArtist").textContent = "从曲库任意歌曲开始无损聆听";
      this._el("playerCover").textContent = "♫";
      this._el("playerBadge").className = "quality-badge hidden";
      if (this._el("mMiniTitle")) {
        this._el("mMiniTitle").textContent = "未播放曲目";
        this._el("mMiniSub").textContent = "从曲库点歌开启无损聆听";
        this._el("mMiniCover").textContent = "♫";
        this._el("mMiniBadge").className = "m-mini-badge hidden";
        this._el("mMiniProgress").style.width = "0%";
        this._el("mpsTitle").textContent = "未播放曲目";
        this._el("mpsArtist").textContent = "从曲库任意歌曲开始无损聆听";
        this._el("mpsCompactTitle").textContent = "—";
        this._el("mpsCompactArtist").textContent = "—";
        this._el("mpsCoverArt").textContent = "♫";
        this._el("mpsCompactCover").textContent = "♫";
        this._el("mpsBackdrop").style.backgroundImage = "";
        this._el("mpsQualityPill").className = "mps-quality-pill hidden";
      }
      this.refreshFavoriteUI();
      return;
    }

    const title = t.title || "未知曲目";
    const subline = [t.artist, t.album].filter(Boolean).join(" · ");
    this._el("playerTitle").textContent = title;
    this._el("playerArtist").textContent = subline;

    const cov = this._el("playerCover");
    const bigCov = this._el("lyricsCoverBig");
    const backdrop = this._el("lyricsBackdrop");
    const mMiniCov = this._el("mMiniCover");
    const mpsCov = this._el("mpsCoverArt");
    const mpsCompactCov = this._el("mpsCompactCover");
    const mpsBackdrop = this._el("mpsBackdrop");
    if (t.cover_url) {
      const imgTag = `<img src="${t.cover_url}" alt="" />`;
      cov.innerHTML = imgTag;
      bigCov.innerHTML = imgTag;
      backdrop.style.backgroundImage = `url("${t.cover_url}")`;
      if (mMiniCov) mMiniCov.innerHTML = imgTag;
      if (mpsCov) mpsCov.innerHTML = imgTag;
      if (mpsCompactCov) mpsCompactCov.innerHTML = imgTag;
      if (mpsBackdrop) mpsBackdrop.style.backgroundImage = `url("${t.cover_url}")`;
    } else {
      cov.textContent = "♫";
      bigCov.textContent = "♫";
      backdrop.style.backgroundImage = "none";
      if (mMiniCov) mMiniCov.textContent = "♫";
      if (mpsCov) mpsCov.textContent = "♫";
      if (mpsCompactCov) mpsCompactCov.textContent = "♫";
      if (mpsBackdrop) mpsBackdrop.style.backgroundImage = "";
    }

    const q = this._qualityLabel(t);
    const badge = this._el("playerBadge");
    if (q.text) {
      badge.textContent = q.text;
      badge.className = `quality-badge ${q.cls}`;
    } else {
      badge.className = "quality-badge hidden";
    }

    // Sync Mobile Mini-Player & Fullscreen Player Sheet metadata
    if (this._el("mMiniTitle")) {
      this._el("mMiniTitle").textContent = title;
      const durText = fmtDurationMs(t.duration_ms);
      this._el("mMiniSub").textContent = `${t.artist || "未知艺人"} · 0:00 / ${durText}`;
      const mBadge = this._el("mMiniBadge");
      if (q.text) {
        mBadge.textContent = t.quality_tier === "HIRES" ? "Hi-Res" : (t.codec || "无损").toUpperCase();
        mBadge.className = `m-mini-badge ${q.cls}`;
      } else {
        mBadge.className = "m-mini-badge hidden";
      }
      this._el("mpsTitle").textContent = title;
      this._el("mpsArtist").textContent = subline || "—";
      this._el("mpsCompactTitle").textContent = title;
      this._el("mpsCompactArtist").textContent = subline || "—";
      this._el("mpsTimeDur").textContent = durText;
      const mPill = this._el("mpsQualityPill");
      const pillParts = [q.text, t.source_storefront ? t.source_storefront : ""].filter(Boolean);
      if (pillParts.length) {
        mPill.textContent = pillParts.join(" · ");
        mPill.className = `mps-quality-pill ${q.cls}`;
      } else {
        mPill.className = "mps-quality-pill hidden";
      }
    }

    this._el("lyricsTrackTitle").textContent = title;
    this._el("lyricsTrackArtist").textContent = subline || "—";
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
    const boxes = [this._el("lyricsScroll"), this._el("mpsLyricsScroll")].filter(Boolean);
    boxes.forEach((box) => {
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

    const dBox = this._el("lyricsScroll");
    const dNodes = dBox.querySelectorAll(".lyric-line");
    dNodes.forEach((n, i) => n.classList.toggle("active", i === idx));
    if (idx >= 0 && dNodes[idx] && !this._el("lyricsOverlay").classList.contains("hidden")) {
      dNodes[idx].scrollIntoView({ behavior: "smooth", block: "center" });
    }

    const mBox = this._el("mpsLyricsScroll");
    if (mBox) {
      const mNodes = mBox.querySelectorAll(".lyric-line");
      mNodes.forEach((n, i) => n.classList.toggle("active", i === idx));
      if (idx >= 0 && mNodes[idx] && this.mobileSheetOpen && this.mobileSheetMode === "lyrics") {
        mNodes[idx].scrollIntoView({ behavior: "smooth", block: "center" });
      }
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
    const mBox = this._el("mpsQueueList");
    const mCount = this._el("mpsQueueCountLbl");
    const mCaption = this._el("mpsQueueCaption");
    if (mCount) mCount.textContent = this.queue.length ? `☰ 待播 (${this.queue.length})` : "☰ 待播";
    if (mCaption) mCaption.textContent = this.queue.length ? `待播队列 · 共 ${this.queue.length} 首` : "待播队列";

    if (!this.queue.length) {
      box.innerHTML = `<div class="empty-state">播放队列为空</div>`;
      if (mBox) mBox.innerHTML = `<div class="empty-state" style="color:rgba(255,255,255,0.55);">播放队列为空</div>`;
      return;
    }
    if (mBox) mBox.innerHTML = "";

    this.queue.forEach((t, i) => {
      const jumpTo = () => {
        this.index = i;
        this.listRequests += 1;
        this._loadCurrent();
      };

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
      row.addEventListener("click", jumpTo);
      box.appendChild(row);

      if (mBox) {
        const mRow = document.createElement("div");
        mRow.className = "mps-queue-row" + (i === this.index ? " playing" : "");
        mRow.innerHTML = `
          <div class="mps-q-thumb">${t.cover_url ? `<img src="${escapeHtml(t.cover_url)}" loading="lazy" alt="" />` : "♫"}</div>
          <div class="mps-q-main">
            <div class="mps-q-title">${escapeHtml(t.title)}</div>
            <div class="mps-q-sub">${escapeHtml(t.artist)}</div>
          </div>
          <span class="mps-q-dur">${i === this.index ? "播放中" : fmtDurationMs(t.duration_ms)}</span>
        `;
        mRow.addEventListener("click", jumpTo);
        mBox.appendChild(mRow);
      }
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
