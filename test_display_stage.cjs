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
