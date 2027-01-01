/* Zero-flicker artistic themes (I/J/K/L/M): sibling chrome shell, field-level patch, never detaches #stage-host. */
const renderCollection = (() => {
  'use strict';

  const many = (n, f) => Array.from({ length: n }, (_, i) => f(i)).join('');
  const svg = (view, body, c = '') =>
    '<svg class="' + c + '" viewBox="' + view + '" aria-hidden="true">' + body + '</svg>';

  const sun = svg(
    '0 0 60 60',
    '<circle cx="30" cy="30" r="15" fill="currentColor"/>' +
      many(
        12,
        (i) =>
          '<path d="M30 3v6" stroke="currentColor" stroke-width="3.6" stroke-linecap="round" transform="rotate(' +
          i * 30 +
          ' 30 30)"/>'
      ),
    'sun'
  );

  const eventIcons = [
    'M12 2v20M3 7l18 10M3 17L21 7M9 4l3 3 3-3M9 20l3-3 3 3M4 10l4-1-1-4M20 10l-4-1 1-4M4 14l4 1-1 4M20 14l-4 1 1 4',
    'M3 21V12Q3 10 5 10H19Q21 10 21 12V21ZM3 15q3 4 6 0 3 4 6 0 3 4 6 0M7 10V6M12 10V4M17 10V6',
    'M12 21L3 12C-3 4 8 0 12 7C16 0 27 4 21 12Z',
  ];

  const tileSvg = svg(
    '0 0 80 80',
    '<rect x="1" y="1" width="78" height="78" fill="#f9f1da"/>' +
      many(
        4,
        (i) =>
          '<g transform="rotate(' +
          90 * i +
          ' 40 40)"><path d="M4 4H34Q16 9 10 27L4 34Z" fill="#138581"/><path d="M40 34Q20 15 40 4Q60 15 40 34" fill="#11504e"/><path d="M40 30Q31 19 40 13Q49 19 40 30M14 14Q36 15 31 31Q15 36 14 14" fill="#db8a42"/><path d="M16 16L29 29" stroke="#fff1cc" stroke-width="2"/></g>'
      ) +
      '<circle cx="40" cy="40" r="8" fill="#128789"/><circle cx="40" cy="40" r="4" fill="#ffe5a3"/>'
  );
  const borderHtml = '<div class="tiles">' + tileSvg.repeat(18) + '</div>';

  const hillsSvg = (() => {
    let seed = 142;
    const rand = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
    return svg(
      '0 0 600 340',
      '<circle cx="406" cy="102" r="52" fill="#cb6446"/>' +
        many(6, (i) => {
          let noise = 0;
          return (
            '<path fill="' +
            ['#c7cfc7', '#aabcb7', '#859f9d', '#628788', '#3e6569', '#24444b'][i] +
            '" d="M0 340 ' +
            many(301, (j) => {
              noise = noise * 0.86 + rand() * 5 - 2.5;
              return (
                'L' +
                j * 2 +
                ' ' +
                (137 + i * 33 + 32 * Math.sin(j / 42 + i * 2) + 14 * Math.sin(j / 19 + i) + noise).toFixed(1)
              );
            }) +
            'L600 340Z"/>'
          );
        }) +
        '<path d="M152 82q13-2 18 7 7-13 22-14m18-21q8-2 12 5 6-9 15-9m22 51q6-2 10 4 3-6 10-7" stroke="#274545" stroke-width="3" fill="none"/>',
      'hills'
    );
  })();

  const smileSvg = svg(
    '0 0 120 120',
    '<path d="' +
      many(36, (i) => {
        const a = (i * Math.PI) / 18;
        const r = i % 2 ? 45 : 58;
        return (i ? 'L' : 'M') + (60 + r * Math.cos(a)) + ' ' + (60 + r * Math.sin(a));
      }) +
      'Z" fill="#ffd33e" stroke="#292048" stroke-width="2.4" stroke-linejoin="round"/><g fill="#292048"><ellipse cx="47" cy="49" rx="4" ry="9"/><ellipse cx="73" cy="49" rx="4" ry="9"/></g><path d="M36 65Q60 98 84 65" fill="none" stroke="#292048" stroke-width="5" stroke-linecap="round"/>',
    'smile'
  );

  const clockSvg = svg(
    '0 0 200 200',
    '<circle cx="100" cy="100" r="99" fill="#fff"/>' +
      many(
        60,
        (i) =>
          '<path transform="rotate(' +
          i * 6 +
          ' 100 100)" d="M100 5v' +
          (i % 5 ? 7 : 19) +
          '" stroke="#16191b" stroke-width="' +
          (i % 5 ? 1.6 : 5) +
          '"/>'
      ) +
      '<path class="hand-hour" d="M100 112V44" transform="rotate(0 100 100)" stroke="#111" stroke-width="9"/>' +
      '<path class="hand-min" d="M100 114V20" transform="rotate(0 100 100)" stroke="#111" stroke-width="6"/>' +
      '<g class="hand-sec" transform="rotate(0 100 100)" fill="#ed3025"><path d="M100 118V27" stroke="#ed3025" stroke-width="2"/><circle cx="100" cy="33" r="8"/><circle cx="100" cy="100" r="5"/></g>',
    'clock'
  );

  let builtIndex = -1;
  let handsTimer = null;
  let artEl = null;

  function ensureArtEl() {
    if (!artEl) {
      artEl = document.getElementById('art-chrome');
    }
    return artEl;
  }

  function updateClockHands() {
    const el = ensureArtEl();
    if (!el || el.hidden || builtIndex !== 4) return;
    if (document.hidden || window.__blackout) return;
    const dial = el.querySelector('.clock');
    if (!dial) return;
    const now = new Date();
    const s = now.getSeconds();
    const m = now.getMinutes() + s / 60;
    const angles = [((now.getHours() % 12) + m / 60) * 30, m * 6, s * 6];
    const h = dial.querySelector('.hand-hour');
    const mn = dial.querySelector('.hand-min');
    const sc = dial.querySelector('.hand-sec');
    if (h) h.setAttribute('transform', 'rotate(' + angles[0] + ' 100 100)');
    if (mn) mn.setAttribute('transform', 'rotate(' + angles[1] + ' 100 100)');
    if (sc) sc.setAttribute('transform', 'rotate(' + angles[2] + ' 100 100)');
  }

  function syncHandsTimer(shouldRun) {
    if (shouldRun) {
      updateClockHands();
      if (!handsTimer) {
        handsTimer = setInterval(updateClockHands, 1000);
      }
    } else if (handsTimer) {
      clearInterval(handsTimer);
      handsTimer = null;
    }
  }

  function buildShell(el, index) {
    const shells = [
      // t0: 岭南花砖 (I)
      () =>
        borderHtml +
        '<section class="art-panel"><div class="dateBlock"><strong data-slot="day"></strong><div><span data-slot="ym"></span><br><b data-slot="week"></b><br><span data-slot="lunar-full"></span></div></div>' +
        '<div class="forecast"><header><span data-slot="weather-head"></span><time data-slot="time"></time></header><div class="strip" data-slot="strip"></div></div></section>' +
        '<div class="events" data-slot="events"></div>',
      // t1: 光影胶卷 (J)
      () =>
        '<header class="art-head"><b>●　家庭影集</b><time data-slot="time"></time><span data-slot="en-date"></span></header>' +
        '<section class="art-panel"><div class="code">35<span>mm</span><br>400</div>' +
        '<div class="filmday"><strong data-slot="mmdd"></strong><span data-slot="week-lunar"></span></div>' +
        '<div class="filmweather" data-slot="weather-film"></div></section>' +
        '<div class="events" data-slot="events"></div>',
      // t2: 远山晴岚 (K)
      () =>
        '<section class="art-panel">' +
        hillsSvg +
        '<div class="year" data-slot="cn-ym"></div><strong data-slot="day"></strong><b data-slot="week"></b>' +
        '<div class="red" data-slot="zodiac-stamp"></div><div class="lunar" data-slot="lunar-label"></div>' +
        '<div class="climate"><time data-slot="time"></time><span data-slot="weather-inline"></span></div></section>' +
        '<div class="events" data-slot="events"></div>',
      // t3: 橘子汽水 (L)
      () =>
        '<header class="art-head"><time data-slot="time"></time><div data-slot="weather-pop"></div></header>' +
        '<section class="art-panel">' +
        smileSvg +
        '<div class="ticket"><b data-slot="m-week"></b><strong data-slot="day"></strong><span data-slot="lunar-or-year"></span></div>' +
        '<div class="events" data-slot="events"></div></section>',
      // t4: 瑞士红钟 (M)
      () =>
        '<section class="art-panel">' +
        clockSvg +
        '<div class="swissdate"><strong data-slot="day"></strong><div data-slot="ym-week"></div></div>' +
        '<div class="gridMonth" data-slot="month-grid"></div>' +
        '<div class="city" data-slot="weather-inline"></div></section>' +
        '<header class="art-head"><time data-slot="time"></time><span data-slot="lunar-full"></span></header>' +
        '<div class="events" data-slot="events"></div>',
    ];
    el.className = 't' + index;
    el.innerHTML = shells[index]();
    builtIndex = index;
  }

  function setSlotText(el, slot, text) {
    const node = el.querySelector('[data-slot="' + slot + '"]');
    if (node && node.textContent !== text) {
      node.textContent = text;
    }
  }

  function setSlotHtml(el, slot, html) {
    const node = el.querySelector('[data-slot="' + slot + '"]');
    if (node && node.innerHTML !== html) {
      node.innerHTML = html;
    }
  }

  function render(ctx) {
    const { theme, cfg, t, day, weather, loading, esc, pad, sky, icon, monthGrid } = ctx;
    const el = ensureArtEl();
    if (!el) return;
    const idx = 'IJKLM'.indexOf(theme);
    if (idx < 0) {
      if (!el.hidden) {
        el.hidden = true;
        el.className = '';
      }
      syncHandsTimer(false);
      return;
    }

    el.hidden = false;
    if (builtIndex !== idx || !el.firstChild) {
      buildShell(el, idx);
    }

    const dateNum = t.getDate();
    const month = t.getMonth() + 1;
    const year = t.getFullYear();
    const weekDay = '星期' + '日一二三四五六'[t.getDay()];
    const lunar = cfg.lunar && day ? day.lunar : '';
    const zodiac = lunar && day.year ? day.year.slice(0, 3) : '';
    const timeStr = pad(t.getHours()) + ':' + pad(t.getMinutes());

    const w = cfg.weather && weather && weather.temp !== undefined ? weather : null;
    const cached = w && Date.now() / 1000 - w.at > 1900;
    const city = cfg.weather ? esc(w?.city || cfg.city) : '';
    const skyText = w ? (cached ? '缓存' : sky(w.code)) : cfg.weather ? (loading ? '更新中' : '离线') : '';
    const temperature = w ? '<b>' + w.temp + '°</b>' : '';
    const glyph = w ? (w.code === 0 ? sun : icon(w.code)) : '';

    const forecastHtml = w
      ? w.forecast
          .slice(0, 6)
          .map(
            ([iso, code, hi, lo], i) =>
              '<div>' +
              (!i && !cached ? '今' : '日一二三四五六'[new Date(iso + 'T12:00').getDay()]) +
              icon(code) +
              hi +
              '/' +
              lo +
              '°</div>'
          )
          .join('')
      : '';

    const eventsHtml = ['festival', 'birthday', 'event']
      .map((key, i) => {
        if (!cfg[key]) return '';
        const [name, n] = day?.[key]?.[0] || [['节日节气', '家人生日', '家庭提醒'][i], null];
        const symbol = svg(
          '0 0 24 24',
          '<path d="' +
            eventIcons[i] +
            '" stroke="currentColor" fill="none" stroke-width="1.65" stroke-linejoin="round" stroke-linecap="round"/>'
        );
        return (
          '<div>' +
          symbol +
          '<span>' +
          esc(name) +
          '</span><small>' +
          (n === null ? '暂无' : n === 0 ? '今天' : n + ' 天后') +
          '</small></div>'
        );
      })
      .join('');

    setSlotText(el, 'time', timeStr);
    setSlotText(el, 'day', String(dateNum));
    setSlotText(el, 'week', weekDay);
    setSlotHtml(el, 'events', eventsHtml);

    if (idx === 0) {
      setSlotText(el, 'ym', year + ' 年 ' + month + ' 月');
      setSlotText(el, 'lunar-full', (zodiac + ' ' + lunar).trim());
      setSlotHtml(el, 'weather-head', cfg.weather ? city + ' ' + skyText + glyph + temperature : '');
      setSlotHtml(el, 'strip', forecastHtml);
    } else if (idx === 1) {
      setSlotText(
        el,
        'en-date',
        t.toLocaleString('en-US', { month: 'short' }).toUpperCase() + '  ' + pad(dateNum) + ' / ' + year
      );
      setSlotText(el, 'mmdd', pad(month) + '.' + pad(dateNum));
      setSlotHtml(el, 'week-lunar', weekDay + (lunar ? '<br>' + esc(lunar) : ''));
      setSlotHtml(
        el,
        'weather-film',
        cfg.weather ? glyph + temperature + (city ? '<span>' + city + '<br>' + skyText + '</span>' : '') : ''
      );
    } else if (idx === 2) {
      const yearText = String(year)
        .split('')
        .map((n) => '〇一二三四五六七八九'[n])
        .join('');
      const monthText = '一 二 三 四 五 六 七 八 九 十 十一 十二'.split(' ')[month - 1];
      setSlotText(el, 'cn-ym', yearText + '年　' + monthText + '月');
      const stampEl = el.querySelector('[data-slot="zodiac-stamp"]');
      const lunarEl = el.querySelector('[data-slot="lunar-label"]');
      if (stampEl) {
        stampEl.hidden = !lunar;
        stampEl.textContent = zodiac.slice(0, 2);
      }
      if (lunarEl) {
        lunarEl.hidden = !lunar;
        lunarEl.textContent = lunar ? '农历' + lunar : '';
      }
      setSlotHtml(el, 'weather-inline', cfg.weather ? glyph + city + ' ' + skyText + ' ' + temperature : '');
    } else if (idx === 3) {
      setSlotHtml(el, 'weather-pop', cfg.weather ? city + '　' + skyText + '　' + temperature : '');
      setSlotText(el, 'm-week', month + ' 月　' + weekDay);
      setSlotText(el, 'lunar-or-year', lunar ? '农历' + lunar : year + ' 年');
    } else if (idx === 4) {
      setSlotHtml(el, 'ym-week', year + '.' + pad(month) + '<br>' + weekDay);
      setSlotHtml(el, 'month-grid', monthGrid(t, true));
      setSlotHtml(el, 'weather-inline', cfg.weather ? glyph + city + ' ' + skyText + ' ' + temperature : '');
      setSlotText(el, 'lunar-full', (zodiac + ' ' + lunar).trim());
    }

    syncHandsTimer(idx === 4 && !document.hidden && !window.__blackout);
  }

  render.onSuspensionChange = () => {
    syncHandsTimer(builtIndex === 4 && artEl && !artEl.hidden && !document.hidden && !window.__blackout);
  };

  return render;
})();
