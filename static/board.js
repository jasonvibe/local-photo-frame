/* Display-side family message board: subtle glass note card with auto-rotation & full drawer. */
window.FamilyBoard = (() => {
  'use strict';

  const ROTATE_MS = 12000;
  const DRAWER_AUTO_CLOSE_MS = 10000;

  let enabled = true;
  let items = [];
  let currentIdx = 0;
  let rotateTimer = null;
  let drawerTimer = null;
  let drawerOpen = false;
  let initialized = false;

  const esc = (s) =>
    String(s).replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;');

  function formatRelativeTime(unixSec) {
    if (!unixSec) return '';
    const d = new Date(unixSec * 1000);
    const now = new Date();
    const diffMs = now.getTime() - d.getTime();
    if (diffMs < 60 * 1000) return '刚刚';
    const pad = (n) => String(n).padStart(2, '0');
    const hm = pad(d.getHours()) + ':' + pad(d.getMinutes());
    const todayStr = now.toDateString();
    const yesterday = new Date(now.getTime() - 86400000);
    if (d.toDateString() === todayStr) return '今天 ' + hm;
    if (d.toDateString() === yesterday.toDateString()) return '昨天 ' + hm;
    return d.getMonth() + 1 + '月' + d.getDate() + '日';
  }

  function formatExpiryHint(expiresAt) {
    if (!expiresAt) return '';
    const now = new Date();
    const exp = new Date(expiresAt * 1000);
    if (exp.toDateString() === now.toDateString()) return '今日有效';
    const daysLeft = Math.ceil((expiresAt * 1000 - Date.now()) / 86400000);
    if (daysLeft <= 1) return '明天过期';
    if (daysLeft <= 7) return daysLeft + '天后过期';
    return '';
  }

  function isSuspended() {
    return Boolean(document.hidden || window.__blackout || drawerOpen);
  }

  function stopRotation() {
    if (rotateTimer) {
      clearInterval(rotateTimer);
      rotateTimer = null;
    }
  }

  function startRotation() {
    stopRotation();
    if (!enabled || items.length <= 1 || isSuspended()) return;
    rotateTimer = setInterval(() => {
      if (isSuspended() || items.length <= 1) return;
      currentIdx = (currentIdx + 1) % items.length;
      renderCard(true);
    }, ROTATE_MS);
  }

  function renderCard(animate) {
    const host = document.getElementById('board-host');
    const qbBtn = document.getElementById('qb-board');
    if (!host) return;

    const surface = document.getElementById('surface');
    const isThemeV = Boolean(surface && surface.classList.contains('V') && surface.classList.contains('cover-theme'));
    const hasItems = items.length > 0;
    const showEmptyDockSlot = enabled && !hasItems && isThemeV;
    const visible = enabled && (hasItems || showEmptyDockSlot);
    host.hidden = !visible;
    host.classList.toggle('is-empty-slot', showEmptyDockSlot);
    if (qbBtn) qbBtn.hidden = !(enabled && hasItems);

    if (!visible) {
      host.replaceChildren();
      stopRotation();
      if (window.FrameHUD && window.FrameHUD.syncDockQr) window.FrameHUD.syncDockQr();
      return;
    }

    if (showEmptyDockSlot) {
      stopRotation();
      host.innerHTML =
        '<div class="board-card is-empty" role="button" tabindex="0" aria-label="扫码发布家庭留言">' +
        '<div class="board-head"><span class="board-author">家庭留言板</span><span class="board-meta">暂无留言</span></div>' +
        '<p class="board-text board-empty-prompt">手机扫码，给家里留一句温暖的话…</p>' +
        '</div>';
      if (window.FrameHUD && window.FrameHUD.syncDockQr) window.FrameHUD.syncDockQr();
      return;
    }

    if (currentIdx >= items.length) currentIdx = 0;
    const msg = items[currentIdx];
    const tone = ['amber', 'sage', 'sky', 'rose'].includes(msg.tone) ? msg.tone : 'amber';
    const relTime = formatRelativeTime(msg.created_at);
    const expHint = formatExpiryHint(msg.expires_at);

    const dots =
      items.length > 1
        ? '<div class="board-dots" aria-hidden="true">' +
          items
            .map((_, idx) => '<span class="board-dot' + (idx === currentIdx ? ' is-on' : '') + '"></span>')
            .join('') +
          '</div>'
        : '';

    const html =
      '<div class="board-card tone-' +
      tone +
      (animate ? ' is-entering' : '') +
      '" role="button" tabindex="0" aria-label="展开全部家庭留言">' +
      '<div class="board-head">' +
      '<span class="board-author">' +
      (msg.pinned ? '<span class="board-pin" aria-label="置顶">★</span>' : '') +
      esc(msg.author || '家人') +
      '</span>' +
      '<span class="board-meta">' +
      esc(relTime) +
      (expHint ? ' · ' + esc(expHint) : '') +
      '</span>' +
      '</div>' +
      '<p class="board-text">' +
      esc(msg.content) +
      '</p>' +
      (items.length > 1
        ? '<div class="board-foot">' + dots + '<span class="board-count">' + (currentIdx + 1) + '/' + items.length + '</span></div>'
        : '') +
      '</div>';

    host.innerHTML = html;
    if (window.FrameHUD && window.FrameHUD.syncDockQr) window.FrameHUD.syncDockQr();
  }

  function renderDrawer() {
    const list = document.getElementById('board-drawer-list');
    if (!list) return;
    if (!items.length) {
      list.innerHTML = '<p class="drawer-empty">暂时没有家庭留言，手机扫码即可发布。</p>';
      return;
    }
    list.innerHTML = items
      .map((msg) => {
        const tone = ['amber', 'sage', 'sky', 'rose'].includes(msg.tone) ? msg.tone : 'amber';
        const expHint = formatExpiryHint(msg.expires_at);
        return (
          '<article class="drawer-item tone-' +
          tone +
          '">' +
          '<div class="drawer-item-head">' +
          '<strong>' +
          (msg.pinned ? '<span class="board-pin">★</span> ' : '') +
          esc(msg.author || '家人') +
          '</strong>' +
          '<span>' +
          esc(formatRelativeTime(msg.created_at)) +
          (expHint ? ' · ' + esc(expHint) : '') +
          '</span>' +
          '</div>' +
          '<p>' +
          esc(msg.content) +
          '</p>' +
          '</article>'
        );
      })
      .join('');
  }

  function openDrawer() {
    const drawer = document.getElementById('board-drawer');
    if (!drawer || !items.length) return;
    drawerOpen = true;
    renderDrawer();
    drawer.hidden = false;
    stopRotation();
    resetDrawerAutoClose();
  }

  function closeDrawer() {
    const drawer = document.getElementById('board-drawer');
    if (drawer) drawer.hidden = true;
    drawerOpen = false;
    clearTimeout(drawerTimer);
    drawerTimer = null;
    startRotation();
  }

  function resetDrawerAutoClose() {
    clearTimeout(drawerTimer);
    drawerTimer = setTimeout(closeDrawer, DRAWER_AUTO_CLOSE_MS);
  }

  function init() {
    if (initialized) return;
    initialized = true;
    const host = document.getElementById('board-host');
    const drawer = document.getElementById('board-drawer');
    const closeBtn = document.getElementById('drawer-close');
    const qbBtn = document.getElementById('qb-board');

    if (host) {
      host.addEventListener('click', (e) => {
        e.stopPropagation();
        if (items.length > 0) {
          openDrawer();
        } else if (window.FrameHUD && window.FrameHUD.openQrModal) {
          window.FrameHUD.openQrModal();
        }
      });
    }
    if (qbBtn) {
      qbBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        openDrawer();
      });
    }
    if (closeBtn) {
      closeBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        closeDrawer();
      });
    }
    if (drawer) {
      drawer.addEventListener('pointerdown', (e) => {
        e.stopPropagation();
        resetDrawerAutoClose();
      });
    }
  }

  function setMessages(nextItems) {
    init();
    const list = Array.isArray(nextItems) ? nextItems : [];
    const prevId = items[currentIdx]?.id;
    items = list;
    const preservedIdx = prevId ? items.findIndex((x) => x.id === prevId) : -1;
    currentIdx = preservedIdx >= 0 ? preservedIdx : 0;
    renderCard(false);
    if (drawerOpen) {
      if (!items.length) closeDrawer();
      else renderDrawer();
    }
    startRotation();
  }

  function setEnabled(flag) {
    init();
    enabled = Boolean(flag);
    renderCard(false);
    if (!enabled && drawerOpen) closeDrawer();
    startRotation();
  }

  function onSuspensionChange() {
    if (isSuspended()) stopRotation();
    else startRotation();
  }

  return {
    setMessages,
    setEnabled,
    openDrawer,
    closeDrawer,
    isDrawerOpen: () => drawerOpen,
    onSuspensionChange,
    getCount: () => items.length,
  };
})();
