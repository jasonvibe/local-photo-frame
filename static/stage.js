/* Dual-buffered photo stage with cost-function collage, N+1 preloading, Ken Burns, and circuit breaker. */
(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.PhotoStage = api;
  }
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  const DECODE_TIMEOUT_MS = 4500;
  const CIRCUIT_THRESHOLD = 3;
  const CIRCUIT_BACKOFFS_MS = [5000, 15000, 30000];
  const AUTO_AMBIENT_CROP_THRESHOLD = 0.36;

  function encodePath(name) {
    return String(name).split('/').map(encodeURIComponent).join('/');
  }

  function buildImageUrl(item) {
    const base = '/image/' + encodePath(item.name) + '?display=1';
    return item.v ? base + '&v=' + encodeURIComponent(String(item.v)) : base;
  }

  function buildThumbUrl(item) {
    const base = '/thumbnail/' + encodePath(item.name);
    return item.v ? base + '?v=' + encodeURIComponent(String(item.v)) : base;
  }

  function shuffled(list, rng) {
    const rand = rng || Math.random;
    const arr = list.slice();
    for (let i = arr.length - 1; i > 0; i--) {
      const j = Math.floor(rand() * (i + 1));
      const tmp = arr[i];
      arr[i] = arr[j];
      arr[j] = tmp;
    }
    return arr;
  }

  function groupCost(group, aspect) {
    const sumR = group.reduce((acc, x) => acc + x.r, 0);
    const safeAspect = aspect > 0 ? aspect : 1.5;
    const logDiff = Math.abs(Math.log(sumR / safeAspect));
    let maxCrop = 0;
    for (const x of group) {
      const slotR = (x.r / sumR) * safeAspect;
      const fit = Math.min(x.r / slotR, slotR / x.r);
      const crop = 1 - fit;
      if (crop > maxCrop) maxCrop = crop;
    }
    return logDiff + maxCrop * 0.6 + (group.length - 1) * 0.06;
  }

  /**
   * Cost-function smart collage planner.
   * - Portrait / near-square screens (aspect < 0.95): always single full portrait (never squeeze 2 portraits).
   * - Landscape screens: compare 1/2/3 portrait grouping by aspect match & crop loss.
   */
  function planSlides(items, aspect, layout) {
    if (!Array.isArray(items) || !items.length) return [];
    const safeAspect = Number.isFinite(aspect) && aspect > 0 ? aspect : 1.5;
    if (layout && layout !== 'auto') {
      return items.map((x) => [x]);
    }
    const out = [];
    const portraits = [];
    for (const item of items) {
      if (!item || typeof item.name !== 'string' || !Number.isFinite(item.r) || item.r <= 0) {
        continue;
      }
      if (item.r >= 0.95) {
        out.push([item]);
      } else {
        portraits.push(item);
      }
    }

    if (safeAspect < 0.95) {
      for (const p of portraits) out.push([p]);
      return out;
    }

    let cursor = 0;
    while (cursor < portraits.length) {
      const remaining = portraits.length - cursor;
      const maxK = Math.min(3, remaining);
      let bestK = 1;
      let bestCost = Infinity;
      for (let k = 1; k <= maxK; k++) {
        const candidate = portraits.slice(cursor, cursor + k);
        const cost = groupCost(candidate, safeAspect);
        if (cost < bestCost) {
          bestCost = cost;
          bestK = k;
        }
      }
      out.push(portraits.slice(cursor, cursor + bestK));
      cursor += bestK;
    }
    return out;
  }

  function computeCropLoss(photoRatio, slotRatio) {
    if (!photoRatio || !slotRatio) return 0;
    return 1 - Math.min(photoRatio / slotRatio, slotRatio / photoRatio);
  }

  function shouldUseAmbientContain(item, slotRatio, fitMode) {
    if (fitMode === 'contain') return true;
    const cropLoss = computeCropLoss(item.r, slotRatio);
    return cropLoss > AUTO_AMBIENT_CROP_THRESHOLD;
  }

  function groupPairs(groups) {
    const pairs = new Set();
    for (const group of groups) {
      for (let a = 0; a < group.length; a++) {
        for (let b = a + 1; b < group.length; b++) {
          pairs.add(JSON.stringify([group[a].name, group[b].name].sort()));
        }
      }
    }
    return pairs;
  }

  function slideSignature(group) {
    return (group || []).map((x) => x.name + '@' + (x.v || 0)).join('|');
  }

  function createController(options) {
    const opts = options || {};
    const doc = opts.document || (typeof document !== 'undefined' ? document : null);
    const win = opts.window || (typeof window !== 'undefined' ? window : null);
    const ImageCtor = opts.Image || (typeof Image !== 'undefined' ? Image : null);

    const meta = new Map();
    const brokenSet = new Set();
    let currentNames = new Set();
    let slides = [];
    let index = 0;
    let history = [];
    let seconds = 15;
    let layout = 'auto';
    let fit = 'cover';
    let motionEnabled = true;
    let manualPaused = false;
    let modePaused = false;
    let sampledMode = false;
    let playlistKey = '';

    let timerId = null;
    let loadGen = 0;
    let animGen = 0;
    let lastEffect = -1;
    let activeAnims = [];
    let kenBurnsAnim = null;
    let consecutiveFailures = 0;
    let circuitTimerId = null;
    let hasShownSlide = false;
    let currentGroup = [];
    const preloadCache = new Map();

    const onSlideChange = typeof opts.onSlideChange === 'function' ? opts.onSlideChange : () => {};
    const onPlaylistChange = typeof opts.onPlaylistChange === 'function' ? opts.onPlaylistChange : () => {};
    const onStatusChange = typeof opts.onStatusChange === 'function' ? opts.onStatusChange : () => {};
    const onBatchExhausted = typeof opts.onBatchExhausted === 'function' ? opts.onBatchExhausted : null;

    function getLayerElements() {
      if (!doc) return { a: null, b: null, winEl: null, skeleton: null };
      return {
        a: doc.getElementById('stage-a'),
        b: doc.getElementById('stage-b'),
        winEl: doc.getElementById('window'),
        skeleton: doc.getElementById('stage-skeleton'),
      };
    }

    let activeSlot = 'a';

    function getActiveAndStandby() {
      const { a, b } = getLayerElements();
      return activeSlot === 'a' ? { active: a, standby: b } : { active: b, standby: a };
    }

    function prefersReducedMotion() {
      try {
        return Boolean(win && win.matchMedia && win.matchMedia('(prefers-reduced-motion: reduce)').matches);
      } catch {
        return false;
      }
    }

    function isSuspended() {
      return Boolean(manualPaused || modePaused || (win && win.__blackout) || (doc && doc.hidden));
    }

    function pictureAspect() {
      const { winEl } = getLayerElements();
      if (winEl && winEl.clientHeight > 0 && winEl.clientWidth > 0) {
        return winEl.clientWidth / winEl.clientHeight;
      }
      if (win && win.innerHeight > 0 && win.innerWidth > 0) {
        return win.innerWidth / win.innerHeight;
      }
      return 1.5;
    }

    function setSkeletonVisible(visible) {
      const { skeleton } = getLayerElements();
      if (skeleton) skeleton.hidden = !visible;
    }

    function stopKenBurns() {
      if (kenBurnsAnim) {
        try {
          kenBurnsAnim.cancel();
        } catch {}
        kenBurnsAnim = null;
      }
    }

    function pauseKenBurns(pause) {
      if (!kenBurnsAnim) return;
      try {
        if (pause) kenBurnsAnim.pause();
        else kenBurnsAnim.play();
      } catch {}
    }

    function resetLayerStyle(layer) {
      if (!layer || !layer.style) return;
      layer.style.zIndex = '';
      layer.style.opacity = '';
      layer.style.transform = '';
    }

    function releaseLayerImages(layer) {
      if (!layer) return;
      resetLayerStyle(layer);
      if (layer.classList && typeof layer.classList.remove === 'function') {
        layer.classList.remove('is-collage');
      }
      if (typeof layer.querySelectorAll === 'function') {
        const imgs = layer.querySelectorAll('img');
        for (const im of imgs) {
          im.onload = null;
          im.onerror = null;
          try {
            im.removeAttribute('src');
          } catch {
            im.src = '';
          }
        }
      }
      if (typeof layer.replaceChildren === 'function') {
        layer.replaceChildren();
      }
    }

    function decodeImage(url, timeoutMs) {
      return new Promise((resolve) => {
        if (!ImageCtor) {
          resolve({ ok: true, url, img: null });
          return;
        }
        const img = new ImageCtor();
        img.decoding = 'async';
        let settled = false;
        const done = (ok) => {
          if (settled) return;
          settled = true;
          clearTimeout(timer);
          resolve({ ok, url, img });
        };
        const timer = setTimeout(() => done(false), timeoutMs || DECODE_TIMEOUT_MS);
        img.onload = () => {
          if (typeof img.decode === 'function') {
            img.decode().then(() => done(true)).catch(() => {
              // Some browsers reject decode() for animated GIFs that already loaded cleanly.
              done(Boolean(img.naturalWidth > 0));
            });
          } else {
            done(true);
          }
        };
        img.onerror = () => done(false);
        img.src = url;
      });
    }

    function preloadGroup(group) {
      if (!group || !group.length) return null;
      const sig = slideSignature(group);
      if (preloadCache.has(sig)) return preloadCache.get(sig);
      if (preloadCache.size >= 3) {
        const oldestKey = preloadCache.keys().next().value;
        preloadCache.delete(oldestKey);
      }
      const ready = Promise.all(
        group.map((item) => decodeImage(buildImageUrl(item), DECODE_TIMEOUT_MS).then((res) => ({ item, ...res })))
      );
      const entry = { sig, group, ready };
      preloadCache.set(sig, entry);
      ready.then((results) => {
        if (results.some((r) => !r.ok) && preloadCache.get(sig) === entry) {
          preloadCache.delete(sig);
        }
      });
      return entry;
    }

    function preloadNext() {
      if (!slides.length || isSuspended()) return;
      const nextIdx = (index + 1) % slides.length;
      if (slides[nextIdx]) {
        preloadGroup(slides[nextIdx]);
      }
    }

    function buildSlideDOM(targetLayer, group) {
      if (!doc || !targetLayer) return;
      const frag = doc.createDocumentFragment();
      const aspect = pictureAspect();
      const sumR = group.reduce((acc, x) => acc + x.r, 0) || 1;
      const isCollage = group.length > 1;
      targetLayer.classList.toggle('is-collage', isCollage);

      for (const item of group) {
        const tile = doc.createElement('section');
        tile.className = 'tile';
        // Normalize flex-grow so sum >= 100 (CSS flexbox leaves blank space if sum(flex-grow) < 1)
        tile.style.flex = ((item.r / sumR) * 100).toFixed(4) + ' 1 0%';
        const slotR = (item.r / sumR) * aspect;
        const ambient = shouldUseAmbientContain(item, slotR, fit);
        if (ambient) {
          tile.classList.add('is-ambient-fit');
          const bg = doc.createElement('img');
          bg.className = 'tile-backdrop';
          bg.alt = '';
          bg.decoding = 'async';
          bg.setAttribute('aria-hidden', 'true');
          bg.src = buildThumbUrl(item);
          tile.append(bg);
        }

        const photo = doc.createElement('img');
        photo.className = 'photo';
        photo.classList.add(item.r < 0.95 ? 'is-portrait' : 'is-landscape');
        if (ambient) photo.classList.add('is-contain');
        photo.alt = '';
        photo.decoding = 'async';
        photo.src = buildImageUrl(item);
        tile.append(photo);
        frag.append(tile);
      }
      targetLayer.replaceChildren(frag);
    }

    function startKenBurns(layer, group) {
      stopKenBurns();
      if (!layer || !motionEnabled || prefersReducedMotion() || seconds < 10 || group.length !== 1) return;
      if (isSuspended()) return;
      const photo = typeof layer.querySelector === 'function' ? layer.querySelector('.photo') : null;
      if (!photo || typeof photo.animate !== 'function') return;
      if (photo.classList && photo.classList.contains('is-contain')) return;
      const dx = (Math.random() < 0.5 ? -1 : 1) * 1.1;
      const dy = (Math.random() < 0.5 ? -1 : 1) * 0.7;
      try {
        kenBurnsAnim = photo.animate(
          [
            { transform: 'scale(1) translate(0%, 0%)' },
            { transform: 'scale(1.042) translate(' + dx.toFixed(2) + '%, ' + dy.toFixed(2) + '%)' },
          ],
          {
            duration: Math.max(10000, seconds * 1000),
            easing: 'linear',
            fill: 'forwards',
          }
        );
      } catch {}
    }

    function clearTimer() {
      if (timerId !== null) {
        clearTimeout(timerId);
        timerId = null;
      }
    }

    function scheduleNext(delayMs) {
      clearTimer();
      if (isSuspended() || !slides.length) return;
      const wait = typeof delayMs === 'number' ? delayMs : seconds * 1000;
      timerId = setTimeout(() => {
        timerId = null;
        if (isSuspended()) return;
        advance(1);
      }, Math.max(1000, wait));
    }

    function handleBrokenItems(failedItems) {
      consecutiveFailures++;
      if (consecutiveFailures >= CIRCUIT_THRESHOLD) {
        const backoff = CIRCUIT_BACKOFFS_MS[Math.min(consecutiveFailures - CIRCUIT_THRESHOLD, CIRCUIT_BACKOFFS_MS.length - 1)];
        onStatusChange({ type: 'error', message: '照片读取异常，正在自动重试…' });
        clearTimeout(circuitTimerId);
        circuitTimerId = setTimeout(() => {
          circuitTimerId = null;
          if (!isSuspended() && slides.length) {
            showCurrent(false);
          }
        }, backoff);
        return true; // circuit tripped: preserve current image & stop cascading
      }

      for (const item of failedItems) {
        brokenSet.add(item.name);
        meta.delete(item.name);
      }
      const failedNames = new Set(failedItems.map((x) => x.name));
      slides = slides.filter((g) => !g.some((x) => failedNames.has(x.name)));
      if (slides.length) {
        index = index % slides.length;
      } else {
        index = 0;
      }
      return false;
    }

    async function showCurrent(immediate) {
      const curLoadGen = ++loadGen;
      const group = slides[index];

      if (!group || !group.length) {
        animGen++;
        activeAnims.forEach((a) => {
          try {
            a.cancel();
          } catch {}
        });
        activeAnims = [];
        clearTimer();
        stopKenBurns();
        const { active, standby } = getActiveAndStandby();
        releaseLayerImages(active);
        releaseLayerImages(standby);
        currentGroup = [];
        hasShownSlide = false;
        setSkeletonVisible(false);
        onSlideChange([]);
        return false;
      }

      if (!hasShownSlide) {
        setSkeletonVisible(true);
      }

      const pre = preloadGroup(group);
      const results = pre ? await pre.ready : [];
      if (curLoadGen !== loadGen) return false;

      const failed = results.filter((r) => !r.ok).map((r) => r.item);
      if (failed.length) {
        // Verify at least one item wasn't already removed during load
        const stillValidFailed = failed.filter((f) => currentNames.has(f.name));
        if (stillValidFailed.length) {
          const tripped = handleBrokenItems(stillValidFailed);
          if (!tripped && slides.length) {
            return showCurrent(immediate);
          }
        }
        return false;
      }

      // Guard against stale async decode after deletion
      if (group.some((item) => !currentNames.has(item.name))) {
        return false;
      }

      consecutiveFailures = 0;
      onStatusChange({ type: 'ok', message: '' });
      setSkeletonVisible(false);

      // Re-read active/standby AFTER async decode in case an earlier transition just completed
      const { active, standby } = getActiveAndStandby();
      const curAnimGen = ++animGen;

      activeAnims.forEach((a) => {
        try {
          a.cancel();
        } catch {}
      });
      activeAnims = [];
      stopKenBurns();
      resetLayerStyle(active);
      resetLayerStyle(standby);

      if (!active || !standby) {
        currentGroup = group;
        hasShownSlide = true;
        onSlideChange(group);
        scheduleNext();
        return true;
      }

      buildSlideDOM(standby, group);

      const reduced = prefersReducedMotion() || !motionEnabled;
      const shouldAnimate = !immediate && hasShownSlide && typeof standby.animate === 'function';

      // Prepare layers with clean inline styles
      resetLayerStyle(standby);
      resetLayerStyle(active);
      standby.classList.remove('is-standby');
      standby.classList.add('is-active');
      standby.setAttribute('aria-hidden', 'false');
      active.classList.remove('is-active');
      active.classList.add('is-standby');
      active.setAttribute('aria-hidden', 'true');
      activeSlot = activeSlot === 'a' ? 'b' : 'a';

      currentGroup = group;
      hasShownSlide = true;
      onSlideChange(group);

      if (shouldAnimate) {
        let incoming;
        let outgoing;
        let duration;
        if (reduced) {
          incoming = [{ opacity: 0 }, { opacity: 1 }];
          outgoing = [{ opacity: 1 }, { opacity: 0 }];
          duration = 300;
        } else {
          let effect = Math.floor(Math.random() * 2);
          if (effect >= lastEffect) effect++;
          lastEffect = effect;
          const dir = Math.random() < 0.5 ? -1 : 1;
          if (effect === 0) {
            incoming = [{ opacity: 0 }, { opacity: 1 }];
            outgoing = [{ opacity: 1 }, { opacity: 0 }];
            duration = 950;
          } else if (effect === 1) {
            incoming = [
              { transform: 'scale(0.985)', opacity: 0 },
              { transform: 'scale(1)', opacity: 1 },
            ];
            outgoing = [
              { transform: 'scale(1)', opacity: 1 },
              { transform: 'scale(1.02)', opacity: 0 },
            ];
            duration = 1100;
          } else {
            incoming = [
              { transform: 'translateX(' + dir * 4 + '%)', opacity: 0 },
              { transform: 'translateX(0)', opacity: 1 },
            ];
            outgoing = [
              { transform: 'translateX(0)', opacity: 1 },
              { transform: 'translateX(' + -dir * 3 + '%)', opacity: 0 },
            ];
            duration = 950;
          }
        }
        const animOpts = { duration, easing: 'cubic-bezier(0.22, 1, 0.36, 1)' };
        standby.style.zIndex = '2';
        active.style.zIndex = '1';
        active.style.opacity = '1';
        const animIn = standby.animate(incoming, animOpts);
        const animOut = active.animate(outgoing, animOpts);
        activeAnims = [animIn, animOut];
        Promise.allSettled([animIn.finished, animOut.finished]).then(() => {
          if (curAnimGen !== animGen) return;
          resetLayerStyle(standby);
          releaseLayerImages(active);
          startKenBurns(standby, group);
          scheduleNext();
          preloadNext();
        });
      } else {
        resetLayerStyle(standby);
        releaseLayerImages(active);
        startKenBurns(standby, group);
        scheduleNext();
        preloadNext();
      }

      return true;
    }

    function regroupSlides() {
      const items = Array.from(meta.values()).filter((x) => currentNames.has(x.name) && !brokenSet.has(x.name));
      if (!items.length) {
        slides = [];
        return;
      }
      const aspect = pictureAspect();
      const previous = groupPairs(slides);
      const lastSig = JSON.stringify((slides[slides.length - 1] || []).map((x) => x.name).sort());
      let best = shuffled(planSlides(shuffled(items), aspect, layout));
      let bestScore = Infinity;

      for (let attempt = 0; attempt < 24; attempt++) {
        const candidate = shuffled(planSlides(shuffled(items), aspect, layout));
        const pairs = groupPairs(candidate);
        let score = 0;
        for (const p of pairs) {
          if (previous.has(p)) score++;
        }
        if (candidate.length > 1 && JSON.stringify(candidate[0].map((x) => x.name).sort()) === lastSig) {
          score++;
        }
        if (score < bestScore) {
          best = candidate;
          bestScore = score;
        }
        if (score === 0) break;
      }
      slides = best;
    }

    function rebuildSlides(triggerRender) {
      const activeKeep = (currentGroup || []).filter(
        (x) => currentNames.has(x.name) && meta.has(x.name) && !brokenSet.has(x.name)
      );
      const keepSet = new Set(activeKeep.map((x) => x.name));
      const rest = Array.from(meta.values()).filter(
        (x) => currentNames.has(x.name) && !brokenSet.has(x.name) && !keepSet.has(x.name)
      );
      const planned = shuffled(planSlides(shuffled(rest), pictureAspect(), layout));
      if (activeKeep.length && hasShownSlide) {
        planned.unshift(activeKeep);
      }
      slides = planned;
      index = 0;
      if (triggerRender || !hasShownSlide || !slides.length) {
        showCurrent(!hasShownSlide || !slides.length);
      } else {
        preloadNext();
      }
    }

    function applyPlaylist(items, info) {
      if (!Array.isArray(items)) return;
      const valid = items.filter((x) => x && typeof x.name === 'string' && Number.isFinite(x.r) && x.r > 0);
      const isSampled = Boolean(info && info.sampled);
      const nextVer = (info && info.version) || '';
      const forceSwap = Boolean(info && info.forceSwap);
      sampledMode = isSampled;

      if (isSampled) {
        meta.clear();
        currentNames = new Set(valid.map((x) => x.name));
        for (const item of valid) {
          if (!brokenSet.has(item.name)) meta.set(item.name, item);
        }
        playlistKey = nextVer + ':' + valid.length;
        const freshList = Array.from(meta.values());
        slides = shuffled(planSlides(shuffled(freshList), pictureAspect(), layout));
        index = 0;
        if (!hasShownSlide || forceSwap || !slides.length) {
          showCurrent(!hasShownSlide);
        } else {
          preloadNext();
        }
        onPlaylistChange(meta.size);
        return;
      }

      const nextNames = new Set(valid.map((x) => x.name));
      let deleted = false;
      for (const n of Array.from(meta.keys())) {
        if (!nextNames.has(n)) {
          meta.delete(n);
          deleted = true;
        }
      }
      for (const n of Array.from(brokenSet)) {
        if (!nextNames.has(n)) brokenSet.delete(n);
      }
      let added = false;
      for (const item of valid) {
        if (brokenSet.has(item.name)) continue;
        const prev = meta.get(item.name);
        if (!prev) {
          added = true;
        }
        meta.set(item.name, item);
      }
      currentNames = nextNames;
      const nextKey = nextVer || valid.map((x) => x.name + ':' + (x.v || 0)).sort().join(',');
      const changed = nextKey !== playlistKey;
      playlistKey = nextKey;

      if (changed || added || deleted || !hasShownSlide) {
        const currentDeleted = currentGroup.some((x) => !currentNames.has(x.name));
        rebuildSlides(currentDeleted || !valid.length || !hasShownSlide);
        onPlaylistChange(meta.size);
      }
    }

    function advance(step) {
      if (!slides.length) return;
      if (step < 0) {
        if (history.length) {
          const prevGroup = history.pop();
          const validPrev = prevGroup.filter((x) => currentNames.has(x.name) && meta.has(x.name));
          if (validPrev.length) {
            const foundIdx = slides.findIndex((g) => slideSignature(g) === slideSignature(validPrev));
            if (foundIdx >= 0) {
              index = foundIdx;
            } else {
              slides.splice(index, 0, validPrev);
            }
            showCurrent(false);
            return;
          }
        }
        index = (index - 1 + slides.length) % slides.length;
        showCurrent(false);
        return;
      }

      if (currentGroup.length) {
        history.push(currentGroup);
        if (history.length > 20) history.shift();
      }

      if (index + 1 >= slides.length) {
        if (sampledMode && onBatchExhausted) {
          onBatchExhausted();
          return;
        }
        regroupSlides();
        index = 0;
      } else {
        index++;
      }
      showCurrent(false);
    }

    function setSeconds(val) {
      const next = Math.max(3, Math.min(300, Number(val) || 15));
      if (next !== seconds) {
        seconds = next;
        if (!isSuspended() && slides.length) {
          scheduleNext();
        }
      }
    }

    function setConfig(cfg) {
      if (!cfg) return;
      const layoutChanged = cfg.layout && cfg.layout !== layout;
      const fitChanged = cfg.fit && cfg.fit !== fit;
      if (cfg.layout) layout = cfg.layout;
      if (cfg.fit) fit = cfg.fit;
      if (typeof cfg.motion === 'boolean') {
        motionEnabled = cfg.motion;
        if (!motionEnabled) stopKenBurns();
      }
      const nextModePaused = cfg.mode === 'calendar';
      const resumeNeeded = modePaused && !nextModePaused;
      modePaused = nextModePaused;

      if (modePaused) {
        clearTimer();
        stopKenBurns();
      } else if (layoutChanged || fitChanged || resumeNeeded) {
        if (slides.length) {
          regroupSlides();
          index = 0;
          showCurrent(false);
        }
      }
    }

    function setManualPaused(paused) {
      manualPaused = Boolean(paused);
      if (manualPaused) {
        clearTimer();
        pauseKenBurns(true);
      } else {
        pauseKenBurns(false);
        if (!isSuspended() && slides.length) {
          scheduleNext();
        }
      }
      return manualPaused;
    }

    function onSuspensionChange() {
      if (isSuspended()) {
        clearTimer();
        pauseKenBurns(true);
      } else {
        pauseKenBurns(false);
        if (slides.length) {
          scheduleNext();
          preloadNext();
        }
      }
    }

    function onResize() {
      if (!slides.length || modePaused) return;
      // Smoothly re-plan without blanking the currently visible frame
      rebuildSlides(false);
      // Re-render current active frame cleanly if collage count changed for new aspect
      const current = slides[index];
      if (current && current.length) {
        const aspect = pictureAspect();
        const isPortraitNow = aspect < 0.95;
        if (isPortraitNow && current.length > 1) {
          regroupSlides();
          index = 0;
          showCurrent(false);
        }
      }
    }

    function destroy() {
      loadGen++;
      animGen++;
      clearTimer();
      clearTimeout(circuitTimerId);
      circuitTimerId = null;
      stopKenBurns();
      activeAnims.forEach((a) => {
        try {
          a.cancel();
        } catch {}
      });
      activeAnims = [];
    }

    return {
      applyPlaylist,
      advance,
      next: () => advance(1),
      prev: () => advance(-1),
      setSeconds,
      setConfig,
      setManualPaused,
      togglePause: () => setManualPaused(!manualPaused),
      isPaused: () => manualPaused,
      onSuspensionChange,
      onResize,
      destroy,
      getCurrentGroup: () => currentGroup.slice(),
      getCount: () => meta.size,
      getSlides: () => slides,
      getMeta: () => meta,
      getBrokenSet: () => brokenSet,
      showCurrent,
    };
  }

  return {
    encodePath,
    buildImageUrl,
    buildThumbUrl,
    planSlides,
    groupCost,
    computeCropLoss,
    shouldUseAmbientContain,
    shuffled,
    createController,
  };
});
