/* Mobile management UI for Family Message Board (/upload). */
(() => {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const form = $('board-form');
  if (!form) return;

  const contentEl = $('board-content');
  const countEl = $('board-char-count');
  const authorEl = $('board-author');
  const toneEl = $('board-tone');
  const expiryEl = $('board-expiry');
  const pinnedEl = $('board-pinned');
  const submitBtn = $('board-submit');
  const cancelBtn = $('board-cancel-edit');
  const statusEl = $('board-status');
  const listEl = $('board-list');
  const summaryEl = $('board-summary');

  let editingId = null;
  let busy = false;
  let items = [];

  const toneLabels = { amber: '暖琥珀', sage: '鼠尾草', sky: '晴空蓝', rose: '珊瑚粉' };

  function showNotice(text, isError) {
    if (!statusEl) return;
    statusEl.textContent = text;
    statusEl.classList.toggle('error', Boolean(isError));
    statusEl.hidden = false;
  }

  function formatDateShort(ts) {
    if (!ts) return '长期有效';
    const d = new Date(ts * 1000);
    return d.getFullYear() + '/' + (d.getMonth() + 1) + '/' + d.getDate() + ' 止';
  }

  function updateCounter() {
    if (!countEl || !contentEl) return;
    countEl.textContent = contentEl.value.trim().length + ' / 140';
  }

  function resetForm() {
    editingId = null;
    contentEl.value = '';
    pinnedEl.checked = false;
    expiryEl.value = '7';
    submitBtn.textContent = '发布留言到相框';
    if (cancelBtn) cancelBtn.hidden = true;
    updateCounter();
  }

  document.querySelectorAll('.author-quick').forEach((btn) => {
    btn.addEventListener('click', () => {
      authorEl.value = btn.dataset.author || '';
    });
  });

  if (contentEl) {
    contentEl.addEventListener('input', updateCounter);
    updateCounter();
  }

  if (cancelBtn) {
    cancelBtn.addEventListener('click', () => {
      resetForm();
      if (statusEl) statusEl.hidden = true;
    });
  }

  function renderList() {
    const activeCount = items.filter((x) => !x.expired).length;
    if (summaryEl) {
      summaryEl.textContent = activeCount ? '当前展示 ' + activeCount + ' 条有效留言' : '暂无有效留言';
    }
    listEl.replaceChildren();
    if (!items.length) {
      const p = document.createElement('p');
      p.className = 'muted board-empty-hint';
      p.textContent = '给家人留句话吧，发布后 5 秒内自动出现在相框封面右下角。';
      listEl.append(p);
      return;
    }

    for (const item of items) {
      const row = document.createElement('article');
      row.className = 'board-admin-item tone-' + item.tone + (item.expired ? ' is-expired' : '');

      const head = document.createElement('div');
      head.className = 'board-admin-head';
      const who = document.createElement('strong');
      who.textContent = (item.pinned ? '★ ' : '') + (item.author || '家人');
      const meta = document.createElement('span');
      meta.className = 'muted';
      meta.textContent =
        (toneLabels[item.tone] || '') +
        ' · ' +
        (item.expired ? '已过期' : formatDateShort(item.expires_at));
      head.append(who, meta);

      const text = document.createElement('p');
      text.className = 'board-admin-text';
      text.textContent = item.content;

      const actions = document.createElement('div');
      actions.className = 'board-admin-actions';

      const pinBtn = document.createElement('button');
      pinBtn.type = 'button';
      pinBtn.textContent = item.pinned ? '取消置顶' : '置顶';
      pinBtn.onclick = () => patchMessage(item.id, { pinned: !item.pinned });

      const editBtn = document.createElement('button');
      editBtn.type = 'button';
      editBtn.textContent = '编辑';
      editBtn.onclick = () => {
        editingId = item.id;
        contentEl.value = item.content;
        authorEl.value = item.author || '';
        toneEl.value = item.tone || 'amber';
        pinnedEl.checked = Boolean(item.pinned);
        expiryEl.value = item.expires_at ? '7' : '';
        submitBtn.textContent = '保存修改';
        if (cancelBtn) cancelBtn.hidden = false;
        updateCounter();
        contentEl.focus();
      };

      const delBtn = document.createElement('button');
      delBtn.type = 'button';
      delBtn.className = 'danger';
      delBtn.textContent = '删除';
      delBtn.onclick = () => deleteMessage(item.id);

      actions.append(pinBtn, editBtn, delBtn);
      row.append(head, text, actions);
      listEl.append(row);
    }
  }

  async function loadMessages() {
    try {
      const r = await fetch('/api/messages?all=1', { cache: 'no-store' });
      if (!r.ok) throw new Error();
      const data = await r.json();
      items = Array.isArray(data.items) ? data.items : [];
      renderList();
    } catch {
      if (summaryEl) summaryEl.textContent = '留言读取失败';
    }
  }

  async function patchMessage(id, payload) {
    if (busy) return;
    busy = true;
    try {
      const r = await fetch('/api/messages/' + encodeURIComponent(id), {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
        body: JSON.stringify(payload),
      });
      const data = await r.json();
      if (!r.ok) throw new Error(data.message || '更新失败');
      await loadMessages();
      showNotice('留言已更新，相框将在 5 秒内同步。', false);
    } catch (err) {
      showNotice(err.message || '操作失败，请重试', true);
    } finally {
      busy = false;
    }
  }

  async function deleteMessage(id) {
    if (busy) return;
    busy = true;
    try {
      const r = await fetch('/api/messages/' + encodeURIComponent(id), {
        method: 'DELETE',
        headers: { Accept: 'application/json' },
      });
      const data = await r.json();
      if (!r.ok) throw new Error(data.message || '删除失败');
      if (editingId === id) resetForm();
      await loadMessages();
      showNotice('留言已删除。', false);
    } catch (err) {
      showNotice(err.message || '删除失败，请重试', true);
    } finally {
      busy = false;
    }
  }

  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (busy) return;
    const content = contentEl.value.trim();
    if (!content) {
      showNotice('请先写点留言内容再发布。', true);
      return;
    }
    const expVal = expiryEl.value;
    const payload = {
      content,
      author: authorEl.value.trim() || '家人',
      tone: toneEl.value,
      pinned: pinnedEl.checked,
      expires_in_days: expVal === '' ? null : Number(expVal),
    };

    busy = true;
    submitBtn.disabled = true;
    try {
      const url = editingId ? '/api/messages/' + encodeURIComponent(editingId) : '/api/messages';
      const method = editingId ? 'PATCH' : 'POST';
      const r = await fetch(url, {
        method,
        headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
        body: JSON.stringify(payload),
      });
      const data = await r.json();
      if (!r.ok) throw new Error(data.message || '保存失败');
      const wasEdit = Boolean(editingId);
      resetForm();
      await loadMessages();
      showNotice(wasEdit ? '留言已修改并同步到相框。' : '留言已发布！5 秒内自动展示在相框封面。', false);
    } catch (err) {
      showNotice(err.message || '网络异常，请稍后重试', true);
    } finally {
      busy = false;
      submitBtn.disabled = false;
    }
  });

  loadMessages();
})();
