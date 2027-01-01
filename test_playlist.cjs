const { test } = require('node:test');
const assert = require('node:assert/strict');
const PhotoStage = require('./static/stage.js');

function createMockDOM(width = 1920, height = 1280) {
  function makeLayer(id) {
    return {
      id,
      children: [],
      style: {},
      classList: {
        set: new Set(),
        add(...cls) { cls.forEach((c) => this.set.add(c)); },
        remove(...cls) { cls.forEach((c) => this.set.delete(c)); },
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
      animate() { return { cancel() {}, finished: Promise.resolve() }; },
    };
  }

  const stageA = makeLayer('stage-a');
  const stageB = makeLayer('stage-b');
  const winEl = { clientWidth: width, clientHeight: height };
  const skeleton = { hidden: true };

  const makeEl = (tag) => ({
    tag,
    style: {},
    _children: [],
    classList: {
      set: new Set(),
      add(...cls) { cls.forEach((c) => this.set.add(c)); },
      contains(c) { return this.set.has(c); },
    },
    setAttribute() {},
    removeAttribute() {},
    append(...nodes) { this._children.push(...nodes); },
  });

  const document = {
    hidden: false,
    getElementById(id) {
      if (id === 'stage-a') return stageA;
      if (id === 'stage-b') return stageB;
      if (id === 'window') return winEl;
      if (id === 'stage-skeleton') return skeleton;
      return null;
    },
    createDocumentFragment: () => makeEl('#fragment'),
    createElement: (tag) => makeEl(tag),
  };

  const window = { innerWidth: width, innerHeight: height, __blackout: false };
  return { document, window, stageA, stageB };
}

const settle = async () => {
  for (let i = 0; i < 30; i++) await Promise.resolve();
};

test('deletion is applied while a new image is still loading; stale load cannot resurrect it', async () => {
  const dom = createMockDOM();
  const pending = [];
  class MockImage {
    set src(url) {
      if (url.includes('slow')) {
        pending.push(() => {
          this.naturalWidth = 800;
          this.naturalHeight = 1200;
          this.onload?.();
        });
      } else {
        this.naturalWidth = 800;
        this.naturalHeight = 1200;
        queueMicrotask(() => this.onload?.());
      }
    }
    decode() { return Promise.resolve(); }
  }

  const ctrl = PhotoStage.createController({
    document: dom.document,
    window: dom.window,
    Image: MockImage,
  });

  ctrl.applyPlaylist([
    { name: 'A.jpg', r: 0.67 },
    { name: 'B.jpg', r: 0.67 },
    { name: 'slow.jpg', r: 0.67 },
  ]);
  await settle();

  ctrl.applyPlaylist([{ name: 'B.jpg', r: 0.67 }]);
  await settle();

  assert.equal(ctrl.getMeta().has('A.jpg'), false, 'deleted photo remains in metadata while loader is busy');
  assert.equal(ctrl.getSlides().flat().some((x) => x.name === 'A.jpg'), false, 'deleted photo remains in playback queue');

  pending.splice(0).forEach((fn) => fn());
  await settle();
  assert.equal(ctrl.getMeta().has('slow.jpg'), false, 'stale load resurrected a deleted photo');
  ctrl.destroy();
});

test('deleting all images empties the queue and both stage layers', async () => {
  const dom = createMockDOM();
  class MockImage {
    set src(_) {
      this.naturalWidth = 800;
      this.naturalHeight = 1200;
      queueMicrotask(() => this.onload?.());
    }
    decode() { return Promise.resolve(); }
  }

  const ctrl = PhotoStage.createController({
    document: dom.document,
    window: dom.window,
    Image: MockImage,
  });

  ctrl.applyPlaylist([{ name: 'A.jpg', r: 0.67 }]);
  await settle();
  assert.equal(ctrl.getSlides().length, 1);

  ctrl.applyPlaylist([]);
  await settle();
  assert.equal(ctrl.getSlides().length, 0);
  assert.equal(dom.stageA.children.length, 0);
  assert.equal(dom.stageB.children.length, 0);
  ctrl.destroy();
});

test('new photos join the queue without a page reload', async () => {
  const dom = createMockDOM();
  class MockImage {
    set src(_) {
      this.naturalWidth = 800;
      this.naturalHeight = 1200;
      queueMicrotask(() => this.onload?.());
    }
    decode() { return Promise.resolve(); }
  }

  const ctrl = PhotoStage.createController({
    document: dom.document,
    window: dom.window,
    Image: MockImage,
  });

  ctrl.applyPlaylist([{ name: 'A.jpg', r: 0.67 }, { name: 'B.jpg', r: 0.67 }]);
  await settle();
  ctrl.applyPlaylist([{ name: 'A.jpg', r: 0.67 }, { name: 'B.jpg', r: 0.67 }, { name: 'C.jpg', r: 0.67 }]);
  await settle();
  assert.equal(ctrl.getSlides().flat().some((x) => x.name === 'C.jpg'), true);
  ctrl.destroy();
});
