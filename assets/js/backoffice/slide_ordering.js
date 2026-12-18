function initializeSlideOrdering(section, csrfToken, positionLabel) {
  const list = section.querySelector('[data-slide-list]');
  const status = section.querySelector('[data-slide-status]');
  const reload = section.querySelector('[data-slide-reload]');
  const rows = () => Array.from(list.children);
  let revision = section.dataset.revision;
  let saving = false;
  let stale = false;
  let drag = null;

  function updatePositions() {
    const items = rows();
    items.forEach((row, index) => {
      row.querySelector('[data-slide-position]').textContent = positionLabel
        .replace('%position%', String(index + 1)).replace('%total%', String(items.length));
      row.querySelector('[data-slide-move="up"]').setAttribute('aria-disabled', String(saving || stale || index === 0));
      row.querySelector('[data-slide-move="down"]').setAttribute('aria-disabled', String(saving || stale || index === items.length - 1));
    });
  }

  function restoreOrder(previous) {
    const focused = document.activeElement;
    list.append(...previous);
    if (list.contains(focused)) focused.focus({ preventScroll: true });
  }

  function announce(message, state) {
    status.dataset.state = state;
    status.textContent = message;
  }

  async function saveOrder(previous) {
    const request = new AbortController();
    const timeout = setTimeout(() => request.abort(), 10000);
    saving = true;
    list.setAttribute('aria-busy', 'true');
    updatePositions();
    announce(section.dataset.savingMessage, 'pending');
    try {
      const response = await fetch(section.dataset.orderUrl, {
        method: 'POST',
        credentials: 'same-origin',
        signal: request.signal,
        headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken },
        body: JSON.stringify({ slide_ids: rows().map(row => Number(row.dataset.slideId)), revision }),
      });
      const result = await response.json();
      if (response.status === 409) {
        stale = true;
        restoreOrder(previous);
        reload.hidden = false;
        announce(result.error, 'error');
        return;
      }
      if (!response.ok) throw new Error(section.dataset.errorMessage);
      revision = result.revision;
      rows().forEach(row => {
        const change = result.changes[row.dataset.slideId];
        if (!change) return;
        const date = row.querySelector('[data-slide-date]');
        date.dateTime = change.updated_at;
        date.textContent = change.date;
        row.querySelector('[data-slide-editor]').textContent = change.editor;
      });
      announce(section.dataset.savedMessage, 'success');
    } catch {
      restoreOrder(previous);
      announce(section.dataset.errorMessage, 'error');
    } finally {
      clearTimeout(timeout);
      saving = false;
      list.removeAttribute('aria-busy');
      updatePositions();
    }
  }

  function move(row, target, placement) {
    const previous = rows();
    const focused = document.activeElement;
    target[placement](row);
    if (row.contains(focused)) focused.focus({ preventScroll: true });
    saveOrder(previous);
  }

  list.addEventListener('click', event => {
    const button = event.target.closest('[data-slide-move]');
    if (!button || button.getAttribute('aria-disabled') === 'true' || drag) return;
    const row = button.closest('[data-slide-id]');
    const up = button.dataset.slideMove === 'up';
    move(row, up ? row.previousElementSibling : row.nextElementSibling, up ? 'before' : 'after');
  });

  function markDestination() {
    drag.target?.removeAttribute('data-slide-drop');
    drag.target = null;
    const target = document.elementFromPoint(drag.x, drag.y)?.closest('[data-slide-id]');
    if (!target || target.parentElement !== list || target === drag.row) return;
    const bounds = target.getBoundingClientRect();
    const before = drag.y < bounds.top + bounds.height / 2;
    if ((before ? target.previousElementSibling : target.nextElementSibling) === drag.row) return;
    drag.target = target;
    drag.placement = before ? 'before' : 'after';
    target.dataset.slideDrop = drag.placement;
  }

  function scrollDuringDrag() {
    const bounds = list.getBoundingClientRect();
    const insideList = drag.x >= bounds.left && drag.x <= bounds.right && drag.y >= bounds.top && drag.y <= bounds.bottom;
    const insideViewport = drag.y >= 0 && drag.y <= window.innerHeight;
    let speed = 0;
    if (insideList && insideViewport) {
      if (drag.y < 72) speed = -12;
      if (drag.y > window.innerHeight - 72) speed = 12;
    }
    if (speed) {
      window.scrollBy({ top: speed, behavior: 'instant' });
      markDestination();
    }
    drag.frame = requestAnimationFrame(scrollDuringDrag);
  }

  function movePreview() {
    const { width, height } = drag.preview.getBoundingClientRect();
    const left = Math.max(8, Math.min(drag.x + 14, window.innerWidth - width - 8));
    const top = Math.max(8, Math.min(drag.y - height - 12, window.innerHeight - height - 8));
    drag.preview.style.left = `${left}px`;
    drag.preview.style.top = `${top}px`;
  }

  list.addEventListener('pointerdown', event => {
    const handle = event.target.closest('[data-slide-drag]');
    if (!handle || saving || stale || drag || !event.isPrimary || event.button !== 0) return;
    drag = {
      handle,
      row: handle.closest('[data-slide-id]'),
      pointerId: event.pointerId,
      startX: event.clientX,
      startY: event.clientY,
      target: null,
      started: false,
    };
    handle.setPointerCapture(event.pointerId);
  });

  list.addEventListener('pointermove', event => {
    if (drag?.pointerId !== event.pointerId) return;
    drag.x = event.clientX;
    drag.y = event.clientY;
    if (!drag.started) {
      if (Math.hypot(drag.x - drag.startX, drag.y - drag.startY) < 6) return;
      drag.started = true;
      drag.row.dataset.slideDragging = '';
      drag.preview = document.createElement('span');
      drag.preview.className = 'management-carousel-drag-preview';
      drag.preview.setAttribute('aria-hidden', 'true');
      drag.preview.textContent = drag.row.querySelector('strong').textContent;
      document.body.append(drag.preview);
      drag.frame = requestAnimationFrame(scrollDuringDrag);
    }
    movePreview();
    markDestination();
  });

  function endDrag(commit) {
    const { handle, row, pointerId, target, placement, frame, preview } = drag;
    drag = null;
    cancelAnimationFrame(frame);
    preview?.remove();
    row.removeAttribute('data-slide-dragging');
    target?.removeAttribute('data-slide-drop');
    if (handle.hasPointerCapture(pointerId)) handle.releasePointerCapture(pointerId);
    if (commit && target) move(row, target, placement);
  }

  list.addEventListener('pointerup', event => {
    if (drag?.pointerId !== event.pointerId) return;
    if (drag.started) {
      drag.x = event.clientX;
      drag.y = event.clientY;
      markDestination();
    }
    endDrag(true);
  });
  for (const eventName of ['pointercancel', 'lostpointercapture']) {
    list.addEventListener(eventName, event => {
      if (drag?.pointerId === event.pointerId) endDrag(false);
    });
  }
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && drag) endDrag(false);
  });
  window.addEventListener('blur', () => {
    if (drag) endDrag(false);
  });
  document.addEventListener('visibilitychange', () => {
    if (document.hidden && drag) endDrag(false);
  });

  list.querySelectorAll('[data-slide-drag], [data-slide-moves]').forEach(control => { control.hidden = false; });
}

document.querySelectorAll('[data-slide-ordering]').forEach(editor => {
  const token = editor.querySelector('[name="csrfmiddlewaretoken"]').value;
  editor.querySelectorAll('[data-slide-kind]').forEach(section => initializeSlideOrdering(section, token, editor.dataset.positionLabel));
  const help = editor.querySelector('[data-slide-order-help]');
  if (help) help.hidden = false;
});
