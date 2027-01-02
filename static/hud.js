/* Editorial Cover HUD + Classic A-G/H HUD + Photo Narrative Caption + Lightweight Touch/Keyboard Controls. */
window.FrameHUD = (() => {
  'use strict';

  const COVER_THEMES = new Set(['V', 'W', 'X']);
  const ARTISTIC_THEMES = new Set(['I', 'J', 'K', 'L', 'M']);
  const QUICK_BAR_HIDE_MS = 6000;
  const CURSOR_HIDE_MS = 3000;

  let cfg = null;
  let day = null;
  let weather = null;
  let weatherLoading = false;
  let photoCount = 0;
  let currentGroup = [];
  let lastPaintKey = '';
  let captionDelayTimer = null;
  let quickBarTimer = null;
  let cursorTimer = null;
  let hasQrImage = false;
  let clockTimer = null;
  let stageRef = null;
  let initialized = false;
  let dockObserver = null;
  let dockSyncRaf = 0;
  let lastDockH = -1;
  let lastDockBottom = -1;
  let lastQrW = -1;

  const el = (id) => document.getElementById(id);
  const esc = (s) =>
    String(s).replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;');
  const pad = (n) => String(n).padStart(2, '0');

  function sky(code) {
    return code === 0
      ? '晴'
      : code <= 2
      ? '多云'
      : code === 3
      ? '阴'
      : code <= 48
      ? '雾'
      : code <= 55
      ? '毛毛雨'
      : code <= 57
      ? '冻雨'
      : code <= 61
      ? '小雨'
      : code <= 63
      ? '中雨'
      : code <= 65
      ? '大雨'
      : code <= 67
      ? '冻雨'
      : code <= 77
      ? '雪'
      : code <= 82
      ? '阵雨'
      : code <= 86
      ? '阵雪'
      : '雷雨';
  }

  function weatherIcon(code) {
    const sun = '<circle cx="22" cy="20" r="13" fill="#f4b337"/>';
    const cloud = '<path d="M12 40a10 10 0 1 1 1-20 14 14 0 1 1 27 3 9 9 0 1 1 0 17Z" fill="#9cc0ca"/>';
    return (
      '<svg viewBox="0 0 54 54" aria-hidden="true">' +
      (code < 3 ? sun : '') +
      (code > 0 ? cloud : '') +
      (code > 48 ? '<path d="M16 44l-3 7m14-7-3 7m14-7-3 7" stroke="#5bb4e5" stroke-width="4" stroke-linecap="round"/>' : '') +
      '</svg>'
    );
  }

  function monthGrid(t, innerOnly) {
    const year = t.getFullYear();
    const m = t.getMonth();
    const cells = [...'一二三四五六日', ...Array((new Date(year, m, 1).getDay() + 6) % 7).fill('')];
    for (let i = 1; i <= new Date(year, m + 1, 0).getDate(); i++) cells.push(i);
    const body = cells
      .map((x) => '<span class="' + (x === t.getDate() ? 'selected' : '') + '">' + x + '</span>')
      .join('');
    return innerOnly ? body : '<div class="month">' + body + '</div>';
  }

  function formatTakenNarrative(takenAt, today) {
    if (!takenAt || typeof takenAt !== 'string') return { dateText: '', agoText: '', onThisDay: false, yearsAgo: 0 };
    const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(takenAt);
    if (!m) return { dateText: '', agoText: '', onThisDay: false, yearsAgo: 0 };
    const y = Number(m[1]);
    const mo = Number(m[2]);
    const d = Number(m[3]);
    const curY = today.getFullYear();
    const curM = today.getMonth() + 1;
    const curD = today.getDate();
    const calendarYears = curY - y;
    const onThisDay = calendarYears >= 1 && mo === curM && d === curD;
    const totalMonths = (curY - y) * 12 + (curM - mo) - (curD < d ? 1 : 0);
    const fullYears = Math.floor(totalMonths / 12);
    let agoText = '';
    if (onThisDay) {
      agoText = calendarYears + ' 年前的今天';
    } else if (fullYears >= 1) {
      agoText = fullYears + ' 年前';
    } else if (totalMonths >= 1) {
      agoText = totalMonths + ' 个月前';
    }
    const theme = resolveTheme();
    const dateText = theme === 'X' ? y + '.' + pad(mo) + '.' + pad(d) : y + ' 年 ' + mo + ' 月';
    return { dateText, agoText, onThisDay, yearsAgo: onThisDay ? calendarYears : Math.max(0, fullYears) };
  }

  function resolveTheme() {
    if (!cfg) return 'V';
    if (cfg.mode === 'calendar' || (photoCount === 0 && cfg.mode !== 'photo')) return 'H';
    if (cfg.mode === 'photo') return 'P';
    return cfg.theme || 'V';
  }

  function buildClassicDatePanel(t, theme) {
    const month = ['C', 'F'].includes(theme);
    const weekday = '星期' + '日一二三四五六'[t.getDay()];
    const lunar = cfg.lunar && day ? '<b>农历 ' + esc(day.lunar) + '</b> ' + esc(day.year) : '';
    const almanac =
      cfg.almanac && day
        ? '<div class="yi"><span class="yi-row"><i class="yi-good">宜</i>' +
          esc(day.good) +
          '</span><span class="yi-row"><i class="yi-bad">忌</i>' +
          esc(day.bad) +
          '</span></div>'
        : '';
    return (
      '<div class="date"><span>' +
      t.getFullYear() +
      ' 年 ' +
      (t.getMonth() + 1) +
      ' 月</span>' +
      (month ? monthGrid(t, false) : '<strong>' + t.getDate() + '</strong>') +
      '<span>' +
      weekday +
      '</span></div>' +
      '<div class="detail"><time>' +
      pad(t.getHours()) +
      ':' +
      pad(t.getMinutes()) +
      '</time>' +
      lunar +
      almanac +
      '</div>'
    );
  }

  function buildClassicForecast() {
    const w = weather;
    if (!w || w.temp === undefined) {
      return '<div class="weather-placeholder">' + esc(cfg.city) + ' · ' + (weatherLoading ? '天气更新中…' : '天气暂不可用') + '</div>';
    }
    const cached = Date.now() / 1000 - w.at > 1900;
    const days = (w.forecast || [])
      .map(
        ([iso, code, hi, lo], i) =>
          '<div>' +
          (!i && !cached ? '今天' : '周' + '日一二三四五六'[new Date(iso + 'T12:00').getDay()]) +
          weatherIcon(code) +
          hi +
          '/' +
          lo +
          '°</div>'
      )
      .join('');
    return (
      '<div class="temp">' +
      weatherIcon(w.code) +
      '<strong>' +
      w.temp +
      '°</strong><b>' +
      esc(w.city || cfg.city) +
      ' · ' +
      sky(w.code) +
      '</b></div>' +
      '<div class="metrics">' +
      (cached
        ? '缓存 · ' + new Date(w.at * 1000).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })
        : '体感 ' + w.feel + '°　湿度 ' + w.humidity + '%　风速 ' + w.wind + ' km/h') +
      '</div><div class="week">' +
      days +
      '</div>'
    );
  }

  function buildClassicReminders(theme) {
    return Object.entries({ festival: '节日 · 节气', birthday: '家人生日', event: '家庭提醒' })
      .filter(([k]) => cfg[k])
      .map(([k, title]) => {
        const list = (day?.[k] || []).slice(0, 'GH'.includes(theme) ? 2 : 1);
        return (
          '<section><h3>' +
          title +
          '</h3>' +
          (list.length
            ? list
                .map(
                  ([name, days]) =>
                    '<div><span>' +
                    esc(name) +
                    '</span><b class="' +
                    (days ? '' : 'now') +
                    '">' +
                    (days ? days + ' 天后' : '今天') +
                    '</b></div>'
                )
                .join('')
            : '<div class="empty-row">暂无</div>') +
          '</section>'
        );
      })
      .join('');
  }

  function updateCoverHud(t, theme) {
    const isCover = COVER_THEMES.has(theme);
    const hudTime = el('hud-time');
    const hudDate = el('hud-date');
    const hudWeek = el('hud-weekday');
    const hudLunar = el('hud-lunar');
    const hudAlmanac = el('hud-almanac');
    const hudWeather = el('hud-weather');
    const hudReminders = el('hud-reminders');

    if (!isCover) return;

    const timeText = pad(t.getHours()) + ':' + pad(t.getMinutes());
    if (hudTime && hudTime.textContent !== timeText) hudTime.textContent = timeText;

    const dateText = t.getFullYear() + '年' + (t.getMonth() + 1) + '月' + t.getDate() + '日';
    if (hudDate && hudDate.textContent !== dateText) hudDate.textContent = dateText;

    const weekText = '星期' + '日一二三四五六'[t.getDay()];
    if (hudWeek && hudWeek.textContent !== weekText) hudWeek.textContent = weekText;

    const lunarText = cfg.lunar && day ? '农历' + day.lunar + ' · ' + day.year.split(' ')[0] : '';
    if (hudLunar) {
      hudLunar.hidden = !lunarText;
      if (hudLunar.textContent !== lunarText) hudLunar.textContent = lunarText;
    }

    if (hudAlmanac) {
      const showAlm = Boolean(cfg.almanac && day && (day.good || day.bad));
      hudAlmanac.hidden = !showAlm;
      if (showAlm) {
        const html =
          '<span class="yi-chip"><i class="yi-good">宜</i>' +
          esc(day.good) +
          '</span><span class="yi-chip"><i class="yi-bad">忌</i>' +
          esc(day.bad) +
          '</span>';
        if (hudAlmanac.innerHTML !== html) hudAlmanac.innerHTML = html;
      }
    }

    if (hudWeather) {
      if (!cfg.weather) {
        hudWeather.hidden = true;
      } else {
        hudWeather.hidden = false;
        const w = weather;
        let html;
        if (!w || w.temp === undefined) {
          html =
            '<div class="cw-main"><span class="cw-city">' +
            esc(cfg.city) +
            '</span><span class="cw-sky">' +
            (weatherLoading ? '天气更新中…' : '天气暂不可用') +
            '</span></div>';
        } else {
          const cached = Date.now() / 1000 - w.at > 1900;
          const miniDays = (w.forecast || [])
            .slice(0, 3)
            .map(([iso, code, hi, lo], i) => {
              const label = i === 0 ? '今' : i === 1 ? '明' : '周' + '日一二三四五六'[new Date(iso + 'T12:00').getDay()];
              return '<span class="cw-day">' + label + ' ' + hi + '/' + lo + '°</span>';
            })
            .join('');
          html =
            '<div class="cw-main">' +
            weatherIcon(w.code) +
            '<strong class="cw-temp">' +
            w.temp +
            '°</strong>' +
            '<div class="cw-place"><span class="cw-city">' +
            esc(w.city || cfg.city) +
            '</span><span class="cw-sky">' +
            esc(sky(w.code)) +
            (cached ? ' · 缓存' : '') +
            '</span></div></div>' +
            '<div class="cw-sub">' +
            '<span>体感 ' +
            w.feel +
            '° · 湿度 ' +
            w.humidity +
            '%</span>' +
            (miniDays ? '<span class="cw-mini">' + miniDays + '</span>' : '') +
            '</div>';
        }
        if (hudWeather.innerHTML !== html) hudWeather.innerHTML = html;
      }
    }

    if (hudReminders) {
      const chips = [];
      for (const [key, tag] of [
        ['birthday', '生日'],
        ['event', '提醒'],
        ['festival', '节气'],
      ]) {
        if (!cfg[key]) continue;
        const rows = (day?.[key] || []).slice(0, 2);
        for (const [name, days] of rows) {
          if (typeof days === 'number' && days <= 30) {
            chips.push({ tag, name, days });
          }
        }
      }
      chips.sort((a, b) => a.days - b.days);
      const top = chips.slice(0, 2);
      hudReminders.hidden = top.length === 0;
      if (top.length) {
        const html = top
          .map(
            (item) =>
              '<span class="rem-chip' +
              (item.days === 0 ? ' is-today' : '') +
              '"><em>' +
              esc(item.tag) +
              '</em><b>' +
              esc(item.name) +
              '</b><i>' +
              (item.days === 0 ? '今天' : item.days + '天后') +
              '</i></span>'
          )
          .join('');
        if (hudReminders.innerHTML !== html) hudReminders.innerHTML = html;
      }
    }
  }

  function updatePhotoCaption(group, stagger) {
    clearTimeout(captionDelayTimer);
    const capEl = el('hud-caption');
    const memBadge = el('hud-badge-memory');
    const qbMeta = el('qb-meta');
    if (!capEl) return;

    const primary = Array.isArray(group) && group.length ? group[0] : null;
    const theme = resolveTheme();
    const captionEnabled = cfg ? cfg.caption !== false : true;

    if (!primary || theme === 'H' || !captionEnabled) {
      capEl.hidden = true;
      if (memBadge) memBadge.hidden = true;
      if (qbMeta) qbMeta.textContent = primary ? primary.name : '';
      return;
    }

    const now = new Date();
    const taken = formatTakenNarrative(primary.taken_at, now);
    const folder = (primary.folder || '').trim();
    const camera = (primary.camera || '').trim();

    if (qbMeta) {
      const metaParts = [taken.dateText, folder, camera].filter(Boolean);
      qbMeta.textContent = metaParts.length ? metaParts.join(' · ') : primary.name;
    }

    if (memBadge) {
      memBadge.hidden = !taken.onThisDay;
      if (taken.onThisDay) {
        memBadge.textContent = '那年今日 · ' + taken.yearsAgo + '年前';
      }
    }

    const lineParts = [];
    if (taken.dateText) lineParts.push('<span class="cap-date">' + esc(taken.dateText) + '</span>');
    if (folder) lineParts.push('<span class="cap-folder">' + esc(folder) + '</span>');
    if (taken.agoText) lineParts.push('<span class="cap-ago">' + esc(taken.agoText) + '</span>');

    if (!lineParts.length && !camera) {
      capEl.hidden = true;
      return;
    }

    const subCamera = camera ? '<span class="cap-camera">' + esc(camera) + '</span>' : '';
    const multiBadge = group.length > 1 ? '<span class="cap-multi">' + group.length + ' 图拼页</span>' : '';
    const html =
      '<div class="cap-main">' +
      lineParts.join('<span class="cap-sep">·</span>') +
      '</div>' +
      (subCamera || multiBadge ? '<div class="cap-sub">' + [subCamera, multiBadge].filter(Boolean).join(' ') + '</div>' : '');

    const apply = () => {
      if (!stagger && !capEl.hidden && capEl.innerHTML === html && capEl.classList.contains('is-visible')) {
        return;
      }
      capEl.innerHTML = html;
      capEl.hidden = false;
      capEl.classList.remove('is-visible');
      void capEl.offsetWidth;
      capEl.classList.add('is-visible');
    };

    if (stagger) {
      capEl.classList.remove('is-visible');
      captionDelayTimer = setTimeout(apply, 220);
    } else {
      apply();
    }
  }

  function clearDockQrMetrics() {
    const rootStyle = document.documentElement.style;
    if (lastDockH !== -1) {
      rootStyle.removeProperty('--v-dock-height');
      lastDockH = -1;
    }
    if (lastDockBottom !== -1) {
      rootStyle.removeProperty('--v-dock-bottom');
      lastDockBottom = -1;
    }
    if (lastQrW !== -1) {
      rootStyle.removeProperty('--v-qr-width');
      lastQrW = -1;
    }
  }

  function syncThemeVDockQr() {
    const surface = el('surface');
    const badge = el('manage-code');
    const dock = surface ? surface.querySelector('.cover-dock') : null;
    const isThemeV = Boolean(surface && surface.classList.contains('V') && surface.classList.contains('cover-theme'));
    if (!isThemeV || !dock || !badge || badge.hidden) {
      clearDockQrMetrics();
      return;
    }
    const dockRect = dock.getBoundingClientRect();
    if (dockRect.height <= 0) return;

    const rootStyle = document.documentElement.style;
    const nextH = Math.round(dockRect.height * 10) / 10;
    const nextBottom = Math.max(0, Math.round((window.innerHeight - dockRect.bottom) * 10) / 10);

    if (Math.abs(nextH - lastDockH) >= 0.4) {
      lastDockH = nextH;
      rootStyle.setProperty('--v-dock-height', nextH + 'px');
    }
    if (Math.abs(nextBottom - lastDockBottom) >= 0.4) {
      lastDockBottom = nextBottom;
      rootStyle.setProperty('--v-dock-bottom', nextBottom + 'px');
    }

    const qrRect = badge.getBoundingClientRect();
    const nextQrW = Math.round(qrRect.width * 10) / 10;
    if (nextQrW > 0 && Math.abs(nextQrW - lastQrW) >= 0.4) {
      lastQrW = nextQrW;
      rootStyle.setProperty('--v-qr-width', nextQrW + 'px');
    }
  }

  function scheduleDockQrSync() {
    if (dockSyncRaf) cancelAnimationFrame(dockSyncRaf);
    dockSyncRaf = requestAnimationFrame(() => {
      dockSyncRaf = 0;
      syncThemeVDockQr();
    });
  }

  function applyQrMode() {
    const badge = el('manage-code');
    const qbQr = el('qb-qr');
    const mode = (cfg && cfg.qr_mode) || 'subtle';
    if (qbQr) qbQr.hidden = !hasQrImage || mode === 'hidden';
    if (!badge) return;
    badge.hidden = !hasQrImage || mode !== 'subtle';
    scheduleDockQrSync();
  }

  function paint(force) {
    if (!cfg) return;
    const surface = el('surface');
    if (!surface) return;
    const theme = resolveTheme();
    const t = new Date();
    const key = [
      theme,
      cfg.version,
      photoCount > 0 ? 1 : 0,
      t.toDateString(),
      t.getHours(),
      t.getMinutes(),
      day?.day,
      weather?.city,
      weather?.at,
      weatherLoading,
      cfg.qr_mode,
    ].join('/');
    if (!force && key === lastPaintKey) return;
    lastPaintKey = key;

    const isCover = COVER_THEMES.has(theme);
    const isArtistic = ARTISTIC_THEMES.has(theme);
    const footerHtml = !isCover && !isArtistic ? buildClassicReminders(theme) : '';
    const classes = [
      theme,
      isCover ? 'cover-theme' : '',
      isArtistic ? 'artistic' : '',
      !footerHtml && !isCover && !isArtistic ? 'no-events' : '',
      cfg.weather ? '' : 'dry',
      cfg.layout === 'portrait' ? 'portrait' : '',
      'qr-mode-' + (cfg.qr_mode || 'subtle'),
    ]
      .filter(Boolean)
      .join(' ');

    if (surface.className !== classes) {
      surface.className = classes;
    }
    surface.dataset.theme = theme;
    surface.style.setProperty('--fit', cfg.fit || 'cover');

    if (typeof renderCollection === 'function') {
      renderCollection({
        surface,
        theme,
        cfg,
        t,
        day,
        weather,
        loading: weatherLoading,
        esc,
        pad,
        sky,
        icon: weatherIcon,
        monthGrid,
      });
    }

    if (isCover) {
      updateCoverHud(t, theme);
    } else if (!isArtistic && theme !== 'P') {
      const calEl = el('calendar');
      const weaEl = el('weather');
      const upEl = el('upcoming');
      const calHtml = buildClassicDatePanel(t, theme);
      const weaHtml = cfg.weather ? buildClassicForecast() : '';
      if (calEl && calEl.innerHTML !== calHtml) calEl.innerHTML = calHtml;
      if (weaEl && weaEl.innerHTML !== weaHtml) weaEl.innerHTML = weaHtml;
      if (upEl && upEl.innerHTML !== footerHtml) upEl.innerHTML = footerHtml;
    }

    updatePhotoCaption(currentGroup, false);
    applyQrMode();
    if (window.FamilyBoard) {
      window.FamilyBoard.setEnabled(cfg.board !== false);
    }
    scheduleDockQrSync();
  }

  function showQuickBar() {
    const bar = el('quick-bar');
    if (!bar) return;
    bar.hidden = false;
    updatePauseButton();
    clearTimeout(quickBarTimer);
    quickBarTimer = setTimeout(() => {
      bar.hidden = true;
    }, QUICK_BAR_HIDE_MS);
  }

  function updatePauseButton() {
    const btn = el('qb-pause');
    if (!btn || !stageRef) return;
    btn.textContent = stageRef.isPaused() ? '继续播放' : '暂停';
  }

  function openQrModal() {
    if (!hasQrImage) return;
    const modal = el('qr-modal');
    if (modal) modal.hidden = false;
  }

  function closeQrModal() {
    const modal = el('qr-modal');
    if (modal) modal.hidden = true;
  }

  function setStatus(type, message) {
    const banner = el('frame-status');
    if (!banner) return;
    if (!message || type === 'ok') {
      banner.hidden = true;
      banner.textContent = '';
      banner.dataset.type = '';
      return;
    }
    banner.dataset.type = type || 'info';
    banner.textContent = message;
    banner.hidden = false;
  }

  function bindInteractions() {
    if (initialized) return;
    initialized = true;

    const surface = el('surface');
    const badge = el('manage-code');
    const modal = el('qr-modal');

    // Cursor auto-hide after 3s idle
    const wakeCursor = () => {
      document.body.classList.add('cursor-active');
      clearTimeout(cursorTimer);
      cursorTimer = setTimeout(() => document.body.classList.remove('cursor-active'), CURSOR_HIDE_MS);
    };
    window.addEventListener('pointermove', wakeCursor, { passive: true });

    if (badge) {
      badge.addEventListener('click', (e) => {
        e.stopPropagation();
        openQrModal();
      });
    }
    if (modal) {
      modal.addEventListener('click', (e) => {
        e.stopPropagation();
        closeQrModal();
      });
    }

    const prevBtn = el('qb-prev');
    const nextBtn = el('qb-next');
    const pauseBtn = el('qb-pause');
    const qrBtn = el('qb-qr');

    if (prevBtn) {
      prevBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        if (stageRef) stageRef.prev();
        showQuickBar();
      });
    }
    if (nextBtn) {
      nextBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        if (stageRef) stageRef.next();
        showQuickBar();
      });
    }
    if (pauseBtn) {
      pauseBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        if (stageRef) stageRef.togglePause();
        showQuickBar();
      });
    }
    if (qrBtn) {
      qrBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        openQrModal();
      });
    }

    if (surface) {
      surface.addEventListener('click', (e) => {
        if (window.__blackout) return;
        if (e.target.closest('#quick-bar, #board-host, #board-drawer, #manage-code, #qr-modal')) return;
        if (window.FamilyBoard && window.FamilyBoard.isDrawerOpen()) {
          window.FamilyBoard.closeDrawer();
          return;
        }
        const rect = surface.getBoundingClientRect();
        const relX = rect.width ? (e.clientX - rect.left) / rect.width : 0.5;
        if (relX < 0.25) {
          if (stageRef) stageRef.prev();
          showQuickBar();
        } else if (relX > 0.75) {
          if (stageRef) stageRef.next();
          showQuickBar();
        } else {
          if (stageRef) stageRef.togglePause();
          showQuickBar();
        }
      });
    }

    window.addEventListener('keydown', (e) => {
      if (window.__blackout) return;
      if (e.key === 'Escape') {
        closeQrModal();
        if (window.FamilyBoard) window.FamilyBoard.closeDrawer();
        const bar = el('quick-bar');
        if (bar) bar.hidden = true;
        return;
      }
      if (e.key === 'ArrowRight') {
        if (stageRef) stageRef.next();
        showQuickBar();
      } else if (e.key === 'ArrowLeft') {
        if (stageRef) stageRef.prev();
        showQuickBar();
      } else if (e.key === ' ') {
        e.preventDefault();
        if (stageRef) stageRef.togglePause();
        showQuickBar();
      }
    });

    // Dynamically keep Theme V QR card strictly equal-height with .cover-dock
    if (typeof ResizeObserver === 'function' && !dockObserver) {
      dockObserver = new ResizeObserver(() => scheduleDockQrSync());
      const dock = surface ? surface.querySelector('.cover-dock') : null;
      if (dock) dockObserver.observe(dock);
      if (badge) dockObserver.observe(badge);
    }
    window.addEventListener('resize', scheduleDockQrSync, { passive: true });
    scheduleDockQrSync();

    // Local 10s minute-check ticker (pure local clock, zero network!)
    clockTimer = setInterval(() => {
      if (!document.hidden && !window.__blackout) {
        paint(false);
      }
    }, 10000);
  }

  return {
    attachStage(stage) {
      stageRef = stage;
      bindInteractions();
    },
    setConfig(nextCfg) {
      cfg = nextCfg;
      paint(true);
    },
    setDay(nextDay) {
      day = nextDay;
      paint(true);
    },
    setWeather(nextWeather, isLoading) {
      if (nextWeather && nextWeather.temp !== undefined) {
        weather = nextWeather;
      }
      weatherLoading = Boolean(isLoading);
      paint(true);
    },
    setPhotoCount(count) {
      photoCount = Number(count) || 0;
      paint(false);
    },
    setSlide(group) {
      currentGroup = Array.isArray(group) ? group : [];
      updatePhotoCaption(currentGroup, true);
    },
    setQrImage(base64) {
      hasQrImage = Boolean(base64);
      const badgeImg = document.querySelector('#manage-code img');
      const modalImg = el('qr-modal-img');
      if (base64) {
        const src = 'data:image/png;base64,' + base64;
        if (badgeImg && badgeImg.src !== src) badgeImg.src = src;
        if (modalImg && modalImg.src !== src) modalImg.src = src;
      }
      applyQrMode();
    },
    setStatus,
    paint,
    openQrModal,
    syncDockQr: syncThemeVDockQr,
  };
})();
