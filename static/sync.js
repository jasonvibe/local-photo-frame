/* Single aggregated display-state synchronizer, lifecycle power-saving, blackout & wake controller. */
(() => {
  'use strict';

  const POLL_AWAKE_MS = 5000;
  const POLL_IDLE_MS = 30000;
  const SEEN_INTERVAL_MS = 60000;
  const WEATHER_REFRESH_MS = 300000;
  const WEATHER_RETRY_MS = 60000;
  const RESIZE_DEBOUNCE_MS = 200;

  const isLocalhost = ['127.0.0.1', 'localhost', '[::1]'].includes(location.hostname);
  window.__blackout = false;

  let pollTimer = null;
  let polling = false;
  let consecutiveNetErrors = 0;

  let lastLibVersion = null;
  let lastLibOnline = null;
  let lastFrameVersion = null;
  let lastMessagesKey = null;
  let lastQrHash = undefined;
  let lastSeenAt = 0;
  let lastSeenVersion = -1;
  let lastDayKey = '';
  let lastWeatherAt = 0;
  let weatherFetching = false;
  let currentCfg = null;
  let currentWeatherCity = '';
  let playlistFetching = false;

  let waking = false;
  let wakeLock = null;

  async function fetchJson(url, timeoutMs) {
    const response = await fetch(url, {
      cache: 'no-store',
      signal: AbortSignal.timeout(timeoutMs || 8000),
    });
    if (!response.ok) {
      throw new Error(url + ' HTTP ' + response.status);
    }
    return { response, data: await response.json() };
  }

  // ---- Compatible blackout overlay + Wake Lock (localhost only) ----
  const blackoutEl = document.getElementById('blackout-screen');

  async function acquireWakeLock() {
    if (wakeLock || !navigator.wakeLock?.request || !window.__blackout) return;
    try {
      const sentinel = await navigator.wakeLock.request('screen');
      if (!window.__blackout) {
        sentinel.release().catch(() => {});
        return;
      }
      wakeLock = sentinel;
      sentinel.addEventListener('release', () => {
        if (wakeLock === sentinel) wakeLock = null;
      });
    } catch {}
  }

  function releaseWakeLock() {
    if (!wakeLock) return;
    const s = wakeLock;
    wakeLock = null;
    s.release().catch(() => {});
  }

  function notifySuspension() {
    stage.onSuspensionChange();
    if (window.FamilyBoard) window.FamilyBoard.onSuspensionChange();
    if (typeof renderCollection === 'function' && renderCollection.onSuspensionChange) {
      renderCollection.onSuspensionChange();
    }
  }

  function setBlackout(off) {
    if (!isLocalhost) return;
    const next = Boolean(off);
    if (window.__blackout === next) return;
    window.__blackout = next;
    if (blackoutEl) blackoutEl.hidden = !next;
    if (next) acquireWakeLock();
    else releaseWakeLock();
    notifySuspension();
    schedulePoll();
  }

  async function wakeScreen() {
    if (!isLocalhost || !window.__blackout || waking) return;
    waking = true;
    try {
      const r = await fetch('/api/display', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ off: false }),
        signal: AbortSignal.timeout(6000),
      });
      if (r.ok) {
        const d = await r.json();
        if (d.off === false) setBlackout(false);
      }
    } catch {} finally {
      waking = false;
      pollState();
    }
  }

  if (isLocalhost && blackoutEl) {
    blackoutEl.addEventListener('pointerdown', wakeScreen);
    blackoutEl.addEventListener('mousedown', wakeScreen);
    window.addEventListener('keydown', () => {
      if (window.__blackout) wakeScreen();
    });
  }

  // ---- Stage wiring ----
  const stage = window.PhotoStage.createController({
    onSlideChange(group) {
      window.FrameHUD.setSlide(group);
    },
    onPlaylistChange(count) {
      window.FrameHUD.setPhotoCount(count);
    },
    onStatusChange(status) {
      if (status.type === 'error') {
        window.FrameHUD.setStatus('error', status.message);
      } else if (lastLibOnline !== false && consecutiveNetErrors === 0) {
        window.FrameHUD.setStatus('ok', '');
      }
    },
    onBatchExhausted() {
      fetchPlaylist(true);
    },
  });

  window.FrameHUD.attachStage(stage);
  window.__frameStage = stage;

  // ---- Detail fetchers (only invoked when version changes) ----
  async function fetchPlaylist(forceSwap) {
    if (playlistFetching) return;
    playlistFetching = true;
    try {
      const { response, data } = await fetchJson('/api/playlist?meta=1', 9000);
      const sampled = response.headers.get('X-Library-Sampled') === '1';
      const version = response.headers.get('X-Library-Version') || '';
      const online = response.headers.get('X-Library-Online') !== '0';
      if (!online) {
        window.FrameHUD.setStatus('offline', '照片目录未连接，请检查移动硬盘');
        return;
      }
      stage.applyPlaylist(data, { sampled, version, forceSwap: Boolean(forceSwap) });
      if (!data.length) {
        window.FrameHUD.setStatus('empty', '当前没有可播放的照片，请扫码上传或检查目录筛选');
      } else {
        window.FrameHUD.setStatus('ok', '');
      }
    } catch (err) {
      console.warn('Playlist sync failed:', err);
    } finally {
      playlistFetching = false;
    }
  }

  async function fetchDayIfNeeded(cfgVersion) {
    const now = new Date();
    const todayStr =
      now.getFullYear() + '-' + String(now.getMonth() + 1).padStart(2, '0') + '-' + String(now.getDate()).padStart(2, '0');
    const key = cfgVersion + ':' + todayStr;
    if (key === lastDayKey) return;
    try {
      const { data } = await fetchJson('/api/day', 8000);
      lastDayKey = key;
      window.FrameHUD.setDay(data);
    } catch (err) {
      console.warn('Day info sync failed:', err);
    }
  }

  async function fetchWeatherIfNeeded(force) {
    if (!currentCfg || !currentCfg.weather || weatherFetching) return;
    const now = Date.now();
    const cityChanged = currentCfg.city !== currentWeatherCity;
    const interval = currentWeatherCity ? WEATHER_REFRESH_MS : WEATHER_RETRY_MS;
    if (!force && !cityChanged && now - lastWeatherAt < interval) return;
    weatherFetching = true;
    lastWeatherAt = now;
    window.FrameHUD.setWeather(null, true);
    try {
      const { data } = await fetchJson('/api/weather', 9000);
      if (data && data.temp !== undefined) {
        currentWeatherCity = data.city || currentCfg.city;
        window.FrameHUD.setWeather(data, false);
      } else {
        window.FrameHUD.setWeather(null, false);
      }
    } catch {
      window.FrameHUD.setWeather(null, false);
    } finally {
      weatherFetching = false;
    }
  }

  async function fetchFrameConfig() {
    try {
      const { data } = await fetchJson('/api/frame', 8000);
      const config = data.config;
      const cityChanged = currentCfg && currentCfg.city !== config.city;
      currentCfg = config;
      lastFrameVersion = config.version;
      stage.setConfig(config);
      window.FrameHUD.setConfig(config);
      await fetchDayIfNeeded(config.version);
      if (config.weather) {
        fetchWeatherIfNeeded(Boolean(cityChanged));
      }
      reportSeen(config.version, true);
    } catch (err) {
      console.warn('Frame config sync failed:', err);
    }
  }

  async function reportSeen(version, force) {
    if (!isLocalhost || typeof version !== 'number') return;
    const now = Date.now();
    if (!force && version === lastSeenVersion && now - lastSeenAt < SEEN_INTERVAL_MS) return;
    try {
      const r = await fetch('/api/frame/seen', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ version }),
        signal: AbortSignal.timeout(3000),
      });
      if (r.ok) {
        lastSeenVersion = version;
        lastSeenAt = now;
      }
    } catch {}
  }

  async function fetchMessages() {
    try {
      const { data } = await fetchJson('/api/messages', 8000);
      if (window.FamilyBoard) {
        window.FamilyBoard.setMessages(data.items || []);
      }
    } catch (err) {
      console.warn('Messages sync failed:', err);
    }
  }

  async function fetchQr(expectedHash) {
    if (!expectedHash) {
      window.FrameHUD.setQrImage(null);
      lastQrHash = null;
      return;
    }
    try {
      const { data } = await fetchJson('/api/management-qr', 5000);
      if (data && data.image) {
        window.FrameHUD.setQrImage(data.image);
        lastQrHash = expectedHash;
      } else {
        window.FrameHUD.setQrImage(null);
        lastQrHash = null;
      }
    } catch {
      // Preserve last valid QR image on transient error to avoid layout jump.
    }
  }

  // ---- Single Aggregated Poll Loop ----
  async function pollState() {
    if (polling) return;
    polling = true;
    try {
      const { data: state } = await fetchJson('/api/display-state', 6000);
      consecutiveNetErrors = 0;

      // 1. Display blackout state
      if (state.display && typeof state.display.off === 'boolean') {
        setBlackout(state.display.off);
      }

      // 2. Settings (dwell interval)
      if (state.settings && state.settings.nextImage) {
        stage.setSeconds(state.settings.nextImage);
      }

      // 3. Frame preferences
      const frameVer = state.frame ? state.frame.version : 0;
      if (lastFrameVersion !== frameVer || !currentCfg) {
        await fetchFrameConfig();
      } else {
        await fetchDayIfNeeded(frameVer);
        fetchWeatherIfNeeded(false);
        reportSeen(frameVer, false);
      }

      // 4. Library state (content_version decoupled from idle scan_gen)
      const lib = state.library || {};
      const online = lib.online !== false;
      const contentVer = lib.content_version || '';
      if (!online) {
        lastLibOnline = false;
        window.FrameHUD.setStatus('offline', '照片目录未连接，请检查移动硬盘');
      } else {
        const cameOnline = lastLibOnline === false;
        lastLibOnline = true;
        if (lastLibVersion !== contentVer || cameOnline) {
          lastLibVersion = contentVer;
          await fetchPlaylist(false);
        } else if (lib.total === 0) {
          window.FrameHUD.setStatus('empty', '当前没有可播放的照片，请扫码上传或检查目录筛选');
        } else {
          window.FrameHUD.setStatus('ok', '');
        }
      }

      // 5. Family message board
      const msgKey = state.messages ? state.messages.effective_version || String(state.messages.version) : '0';
      if (lastMessagesKey !== msgKey) {
        lastMessagesKey = msgKey;
        await fetchMessages();
      }

      // 6. Management QR
      const nextQrHash = state.qr_hash || null;
      if (lastQrHash !== nextQrHash) {
        await fetchQr(nextQrHash);
      }
    } catch (err) {
      consecutiveNetErrors++;
      if (consecutiveNetErrors >= 3) {
        window.FrameHUD.setStatus('reconnecting', '相框服务重连中…');
      }
      console.warn('Display state poll failed:', err);
    } finally {
      polling = false;
      schedulePoll();
    }
  }

  function schedulePoll() {
    clearTimeout(pollTimer);
    const idle = Boolean(document.hidden || window.__blackout);
    pollTimer = setTimeout(pollState, idle ? POLL_IDLE_MS : POLL_AWAKE_MS);
  }

  // ---- Lifecycle Events ----
  let resizeTimer = null;
  window.addEventListener('resize', () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => stage.onResize(), RESIZE_DEBOUNCE_MS);
  });

  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && window.__blackout) {
      acquireWakeLock();
    }
    notifySuspension();
    if (!document.hidden) {
      pollState();
    } else {
      schedulePoll();
    }
  });

  window.addEventListener('online', () => pollState());
  window.addEventListener('pageshow', () => pollState());

  // Kick off immediately
  pollState();
})();
