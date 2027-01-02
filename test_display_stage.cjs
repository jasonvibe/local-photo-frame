const { test } = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const PhotoStage = require('./static/stage.js');

test('smart collage keeps portraits single full-frame on portrait displays (768x1024 & 1080x1920)', () => {
  const portraits = [
    { name: 'p1.jpg', r: 0.75 },
    { name: 'p2.jpg', r: 0.67 },
    { name: 'p3.jpg', r: 0.56 },
  ];
  const groups34 = PhotoStage.planSlides(portraits, 768 / 1024, 'auto');
  assert.equal(groups34.length, 3);
  assert.ok(groups34.every((g) => g.length === 1), 'portrait viewport must never squeeze 2 portraits side-by-side');

  const groups916 = PhotoStage.planSlides(portraits, 1080 / 1920, 'auto');
  assert.equal(groups916.length, 3);
  assert.ok(groups916.every((g) => g.length === 1));
});

test('smart collage pairs portraits cleanly on 1280x800 landscape and triples on 21:9 ultrawide', () => {
  const portraits = [
    { name: 'p1.jpg', r: 0.67 },
    { name: 'p2.jpg', r: 0.67 },
    { name: 'p3.jpg', r: 0.67 },
  ];
  const surface = PhotoStage.planSlides(portraits, 1280 / 800, 'auto');
  assert.equal(surface[0].length, 2);

  const ultrawide = PhotoStage.planSlides(portraits, 2560 / 1080, 'auto');
  assert.equal(ultrawide[0].length, 3);
});

test('auto ambient contain fallback protects extreme aspect mismatches (>36% crop loss)', () => {
  // 9:19.5 tall phone photo on 16:9 wide screen would lose >70% under cover -> auto ambient contain
  assert.equal(PhotoStage.shouldUseAmbientContain({ name: 'tall.jpg', r: 9 / 19.5 }, 16 / 9, 'cover'), true);
  // 21:9 panorama on 3:4 portrait screen -> auto ambient contain
  assert.equal(PhotoStage.shouldUseAmbientContain({ name: 'pano.jpg', r: 21 / 9 }, 3 / 4, 'cover'), true);
  // 3:2 landscape on 16:10 screen -> clean full-bleed cover
  assert.equal(PhotoStage.shouldUseAmbientContain({ name: 'hero.jpg', r: 1.5 }, 1.6, 'cover'), false);
  // Explicit contain always uses ambient/matte contain
  assert.equal(PhotoStage.shouldUseAmbientContain({ name: 'hero.jpg', r: 1.5 }, 1.6, 'contain'), true);
});

test('circuit breaker isolates broken photos without cascading wipe and preserves active slide', async () => {
  const statuses = [];
  let failAll = false;
  const loadedUrls = [];

  class FlakyImage {
    set src(url) {
      loadedUrls.push(url);
      if (failAll || url.includes('broken')) {
        queueMicrotask(() => this.onerror?.());
      } else {
        this.naturalWidth = 1200;
        this.naturalHeight = 800;
        queueMicrotask(() => this.onload?.());
      }
    }
    decode() { return Promise.resolve(); }
  }

  function makeLayer(id) {
    return {
      id,
      children: [],
      style: {},
      classList: {
        set: new Set(),
        add(...c) { c.forEach((x) => this.set.add(x)); },
        remove(...c) { c.forEach((x) => this.set.delete(x)); },
        toggle() {},
        contains() { return false; },
      },
      setAttribute() {},
      replaceChildren(...nodes) { this.children = nodes; },
      querySelectorAll() { return []; },
      querySelector() { return null; },
      animate() { return { cancel() {}, finished: Promise.resolve() }; },
    };
  }
  const stageA = makeLayer('stage-a');
  const stageB = makeLayer('stage-b');
  const doc = {
    hidden: false,
    getElementById: (id) => ({ 'stage-a': stageA, 'stage-b': stageB, window: { clientWidth: 1280, clientHeight: 800 } }[id] || null),
    createDocumentFragment: () => ({ append() {} }),
    createElement: () => ({ style: {}, classList: { add() {}, contains() { return false; } }, setAttribute() {}, append() {} }),
  };

  const ctrl = PhotoStage.createController({
    document: doc,
    window: { innerWidth: 1280, innerHeight: 800, __blackout: false },
    Image: FlakyImage,
    onStatusChange: (s) => statuses.push(s),
  });

  ctrl.applyPlaylist([
    { name: 'good1.jpg', r: 1.5, v: 100 },
    { name: 'good2.jpg', r: 1.5, v: 101 },
    { name: 'good3.jpg', r: 1.5, v: 102 },
    { name: 'good4.jpg', r: 1.5, v: 103 },
    { name: 'good5.jpg', r: 1.5, v: 104 },
  ]);
  for (let i = 0; i < 30; i++) await Promise.resolve();
  assert.equal(ctrl.getCurrentGroup().length, 1);
  // Preload must have warmed next slide URL with ?v= fingerprint
  assert.ok(loadedUrls.some((u) => u.includes('&v=')), 'image URL should include mtime version fingerprint');

  // Simulate total network/drive failure: advance past preloaded slide -> 3 uncached slides fail -> trips breaker
  failAll = true;
  ctrl.next();
  for (let i = 0; i < 20; i++) await Promise.resolve();
  ctrl.next();
  for (let i = 0; i < 40; i++) await Promise.resolve();
  assert.ok(statuses.some((s) => s.type === 'error'), 'circuit breaker should emit error status');
  assert.ok(ctrl.getMeta().size > 0, 'circuit breaker must NOT wipe entire playlist to empty');
  ctrl.destroy();
});

test('collection.js never detaches #stage-host or rebuilds SVG shell across minute ticks', () => {
  const code = fs.readFileSync(__dirname + '/static/collection.js', 'utf8');
  let shellWrites = 0;
  let stageHostTouched = false;
  const slots = new Map();
  const makeSlot = () => ({ textContent: '', innerHTML: '', hidden: false });
  const artChrome = {
    hidden: true,
    className: '',
    firstChild: null,
    _html: '',
    set innerHTML(val) {
      shellWrites++;
      this._html = val;
      this.firstChild = {};
    },
    get innerHTML() { return this._html; },
    querySelector(sel) {
      const m = /data-slot="([^"]+)"/.exec(sel);
      if (m) {
        if (!slots.has(m[1])) slots.set(m[1], makeSlot());
        return slots.get(m[1]);
      }
      return null;
    },
  };
  const stageHost = {
    remove() { stageHostTouched = true; },
    append() { stageHostTouched = true; },
  };
  const ctx = vm.createContext({
    document: {
      hidden: false,
      getElementById: (id) => (id === 'art-chrome' ? artChrome : id === 'stage-host' ? stageHost : null),
    },
    window: { __blackout: false },
    setInterval: () => 1,
    clearInterval: () => {},
    Date,
    Array,
    Math,
    String,
  });
  vm.runInContext(code + '\nthis._render = renderCollection;', ctx);
  const baseArgs = {
    surface: {},
    theme: 'K',
    cfg: { weather: true, lunar: true, festival: true, birthday: true, event: true, city: '中山南头' },
    day: { lunar: '冬月廿五', year: '丙午年', festival: [['冬至', 5]], birthday: [], event: [] },
    weather: { city: '中山南头', temp: 22, code: 0, at: Date.now() / 1000, forecast: [['2027-01-02', 0, 24, 16]] },
    loading: false,
    esc: (s) => String(s),
    pad: (n) => String(n).padStart(2, '0'),
    sky: () => '晴',
    icon: () => '<svg></svg>',
    monthGrid: () => '<span>1</span>',
  };

  ctx._render({ ...baseArgs, t: new Date('2027-01-02T09:00:00') });
  ctx._render({ ...baseArgs, t: new Date('2027-01-02T09:01:00') });
  ctx._render({ ...baseArgs, t: new Date('2027-01-02T09:02:00') });

  assert.equal(shellWrites, 1, 'artistic SVG shell must be built only once per theme, not every minute');
  assert.equal(stageHostTouched, false, 'collection.js must never touch or re-parent #stage-host');
  assert.equal(slots.get('time').textContent, '09:02', 'clock time slot must patch cleanly in place');
});

test('collage transition interruption and immediate redraw clear inline opacity/zIndex and is-collage on standby', async () => {
  const pendingAnims = [];
  function makeLayer(id) {
    return {
      id,
      children: [],
      style: { zIndex: '', opacity: '', transform: '' },
      classList: {
        set: new Set(id === 'stage-a' ? ['stage-layer', 'is-active'] : ['stage-layer', 'is-standby']),
        add(...c) { c.forEach((x) => this.set.add(x)); },
        remove(...c) { c.forEach((x) => this.set.delete(x)); },
        toggle(c, force) {
          const on = force === undefined ? !this.set.has(c) : Boolean(force);
          if (on) this.set.add(c);
          else this.set.delete(c);
        },
        contains(c) { return this.set.has(c); },
      },
      setAttribute() {},
      replaceChildren(...nodes) {
        this.children = [];
        for (const n of nodes) {
          if (n && Array.isArray(n._children)) this.children.push(...n._children);
          else this.children.push(n);
        }
      },
      querySelectorAll() { return []; },
      querySelector() { return null; },
      animate() {
        let resolveDone;
        const finished = new Promise((r) => { resolveDone = r; });
        const anim = {
          cancelled: false,
          cancel() { this.cancelled = true; resolveDone(); },
          finishNow() { resolveDone(); },
          finished,
        };
        pendingAnims.push(anim);
        return anim;
      },
    };
  }

  class FastImage {
    set src(_) {
      this.naturalWidth = 800;
      this.naturalHeight = 1200;
      queueMicrotask(() => this.onload?.());
    }
    decode() { return Promise.resolve(); }
  }

  const stageA = makeLayer('stage-a');
  const stageB = makeLayer('stage-b');
  const makeEl = (tag) => ({
    tag,
    style: {},
    _children: [],
    classList: {
      set: new Set(),
      add(...c) { c.forEach((x) => this.set.add(x)); },
      contains(c) { return this.set.has(c); },
    },
    setAttribute() {},
    removeAttribute() {},
    append(...nodes) { this._children.push(...nodes); },
  });
  const doc = {
    hidden: false,
    getElementById: (id) => ({ 'stage-a': stageA, 'stage-b': stageB, window: { clientWidth: 1280, clientHeight: 800 } }[id] || null),
    createDocumentFragment: () => makeEl('#fragment'),
    createElement: (t) => makeEl(t),
  };

  const ctrl = PhotoStage.createController({
    document: doc,
    window: { innerWidth: 1280, innerHeight: 800, __blackout: false },
    Image: FastImage,
  });

  // Two portraits form a collage (is-collage), plus two landscapes
  ctrl.applyPlaylist([
    { name: 'p1.jpg', r: 0.67, v: 1 },
    { name: 'p2.jpg', r: 0.67, v: 2 },
    { name: 'l1.jpg', r: 1.5, v: 3 },
    { name: 'l2.jpg', r: 1.5, v: 4 },
  ]);
  for (let i = 0; i < 30; i++) await Promise.resolve();

  // Trigger animated transition, interrupt mid-flight with rapid next(), then immediate non-animated redraw
  ctrl.next();
  for (let i = 0; i < 10; i++) await Promise.resolve();
  ctrl.next();
  for (let i = 0; i < 10; i++) await Promise.resolve();
  await ctrl.showCurrent(true);
  for (let i = 0; i < 20; i++) await Promise.resolve();

  const active = stageA.classList.contains('is-active') ? stageA : stageB;
  const standby = active === stageA ? stageB : stageA;

  assert.equal(standby.classList.contains('is-standby'), true);
  assert.equal(standby.classList.contains('is-collage'), false, 'standby layer must not keep is-collage black background');
  assert.equal(standby.children.length, 0, 'standby layer must be empty after release');
  assert.equal(standby.style.opacity, '', 'standby layer must not retain inline opacity');
  assert.equal(standby.style.zIndex, '', 'standby layer must not retain inline zIndex');
  assert.equal(active.style.opacity, '', 'active layer must have clean inline opacity');
  assert.equal(active.style.zIndex, '', 'active layer must have clean inline zIndex');
  assert.ok(active.children.length >= 1, 'active layer must render the current slide');
  ctrl.destroy();
});

test('slow cold decode of next slide does not block previous transition from cleaning up standby layer', async () => {
  const pendingAnims = [];
  const slowDecodes = [];
  let holdDecodes = false;

  function makeLayer(id) {
    return {
      id,
      children: [],
      style: { zIndex: '', opacity: '', transform: '' },
      classList: {
        set: new Set(id === 'stage-a' ? ['stage-layer', 'is-active'] : ['stage-layer', 'is-standby']),
        add(...c) { c.forEach((x) => this.set.add(x)); },
        remove(...c) { c.forEach((x) => this.set.delete(x)); },
        toggle(c, force) {
          const on = force === undefined ? !this.set.has(c) : Boolean(force);
          if (on) this.set.add(c);
          else this.set.delete(c);
        },
        contains(c) { return this.set.has(c); },
      },
      setAttribute() {},
      replaceChildren(...nodes) {
        this.children = [];
        for (const n of nodes) {
          if (n && Array.isArray(n._children)) this.children.push(...n._children);
          else this.children.push(n);
        }
      },
      querySelectorAll() { return []; },
      querySelector() { return null; },
      animate() {
        let resolveDone;
        const finished = new Promise((r) => { resolveDone = r; });
        const anim = { cancel() { resolveDone(); }, finishNow() { resolveDone(); }, finished };
        pendingAnims.push(anim);
        return anim;
      },
    };
  }

  class MixedSpeedImage {
    set src(_) {
      if (holdDecodes) {
        slowDecodes.push(() => {
          this.naturalWidth = 1200;
          this.naturalHeight = 800;
          this.onload?.();
        });
      } else {
        this.naturalWidth = 1200;
        this.naturalHeight = 800;
        queueMicrotask(() => this.onload?.());
      }
    }
    decode() { return Promise.resolve(); }
  }

  const stageA = makeLayer('stage-a');
  const stageB = makeLayer('stage-b');
  const makeEl = (tag) => ({
    tag,
    style: {},
    _children: [],
    classList: { set: new Set(), add(...c) { c.forEach((x) => this.set.add(x)); }, contains() { return false; } },
    setAttribute() {},
    removeAttribute() {},
    append(...nodes) { this._children.push(...nodes); },
  });
  const doc = {
    hidden: false,
    getElementById: (id) => ({ 'stage-a': stageA, 'stage-b': stageB, window: { clientWidth: 1280, clientHeight: 800 } }[id] || null),
    createDocumentFragment: () => makeEl('#fragment'),
    createElement: (t) => makeEl(t),
  };

  const ctrl = PhotoStage.createController({
    document: doc,
    window: { innerWidth: 1280, innerHeight: 800, __blackout: false },
    Image: MixedSpeedImage,
  });

  try {
    ctrl.applyPlaylist([
      { name: 'fast1.jpg', r: 1.5, v: 1 },
      { name: 'fast2.jpg', r: 1.5, v: 2 },
      { name: 'fast3.jpg', r: 1.5, v: 3 },
      { name: 'fast4.jpg', r: 1.5, v: 4 },
    ]);
    for (let i = 0; i < 20; i++) await Promise.resolve();

    // Start animated transition #1 -> pendingAnims holds active transition
    ctrl.next();
    for (let i = 0; i < 10; i++) await Promise.resolve();
    assert.ok(pendingAnims.length >= 2, 'transition #1 animations should be running');

    // Now hold decodes for the next uncached slide and request next() -> bumps loadGen, MUST NOT invalidate animGen!
    holdDecodes = true;
    ctrl.next();
    // Finish transition #1 animations BEFORE next slide finishes decoding
    pendingAnims.splice(0).forEach((a) => a.finishNow());
    for (let i = 0; i < 20; i++) await Promise.resolve();

    const standby = stageA.classList.contains('is-standby') ? stageA : stageB;
    assert.equal(standby.children.length, 0, 'completed transition must still clean up standby even while next cold slide is decoding');
    assert.equal(standby.style.opacity, '');
    assert.equal(standby.style.zIndex, '');
    // Resolve slow decode cleanly without holding subsequent preloadNext()
    holdDecodes = false;
    slowDecodes.splice(0).forEach((fn) => fn());
    for (let i = 0; i < 20; i++) await Promise.resolve();
  } finally {
    ctrl.destroy();
  }
});
