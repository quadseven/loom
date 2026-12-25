(() => {
  const sheet = document.querySelector('#more-sheet');
  const backdrop = document.querySelector('.sheet-backdrop');
  const opener = document.querySelector('[data-more-open]');
  const closeButtons = document.querySelectorAll('[data-more-close]');
  const FOCUSABLE_SELECTOR = [
    'a[href]',
    'button:not([disabled])',
    'input:not([disabled]):not([type="hidden"])',
    'select:not([disabled])',
    'textarea:not([disabled])',
    '[tabindex]:not([tabindex="-1"])',
  ].join(', ');

  function isVisible(element) {
    if (element.hidden || element.closest?.('[hidden], [inert]')) return false;
    if (typeof window.getComputedStyle === 'function') {
      const style = window.getComputedStyle(element);
      if (style && (style.display === 'none' || style.visibility === 'hidden')) return false;
    }
    if (typeof element.getClientRects === 'function' && element.getClientRects().length === 0) {
      return false;
    }
    return true;
  }

  function getFocusableElements(container) {
    return Array.from(container.querySelectorAll(FOCUSABLE_SELECTOR)).filter(isVisible);
  }

  function setBackgroundInert(open) {
    Array.from(document.body.children).forEach((child) => {
      if (child === sheet || child === backdrop || child.contains?.(sheet)) return;
      child.inert = open;
    });
  }

  function trapFocus(container, event) {
    if (event.key !== 'Tab' || event.altKey || event.ctrlKey || event.metaKey) return;
    const focusable = getFocusableElements(container);
    if (focusable.length === 0) {
      event.preventDefault();
      return;
    }
    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    const active = document.activeElement;
    if (event.shiftKey) {
      if (active === first || !container.contains(active)) {
        event.preventDefault();
        last.focus();
      }
    } else if (active === last || !container.contains(active)) {
      event.preventDefault();
      first.focus();
    }
  }

  function setSheet(open) {
    if (!sheet || !backdrop) return;
    sheet.hidden = !open;
    backdrop.hidden = !open;
    setBackgroundInert(open);
    if (opener) opener.setAttribute('aria-expanded', String(open));
    document.body.style.overflow = open ? 'hidden' : '';
    if (open) (getFocusableElements(sheet)[0] || sheet.querySelector('button, a'))?.focus();
    else opener?.focus();
  }

  opener?.addEventListener('click', () => setSheet(true));
  closeButtons.forEach((button) => button.addEventListener('click', () => setSheet(false)));
  document.addEventListener('keydown', (event) => {
    if (!sheet || sheet.hidden) return;
    if (event.key === 'Escape') {
      setSheet(false);
      return;
    }
    if (event.key === 'Tab') trapFocus(sheet, event);
  });

  const themeButtons = document.querySelectorAll('[data-theme-toggle]');

  function currentTheme() {
    return document.documentElement.dataset.theme
      || (matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark');
  }

  // Each button names the theme it switches to; its aria-label also names the one showing.
  function syncThemeButtons() {
    const current = currentTheme();
    const next = current === 'dark' ? 'light' : 'dark';
    const word = next === 'dark' ? 'Dark' : 'Light';
    themeButtons.forEach((button) => {
      button.textContent = word;
      button.setAttribute('aria-label', `${word} theme (${current} theme is on)`);
    });
  }

  function saveTheme(theme) {
    document.documentElement.dataset.theme = theme;
    document.cookie = `loom-theme=${theme}; Path=/; Max-Age=31536000; SameSite=Lax`;
    syncThemeButtons();
  }

  const savedTheme = document.cookie.split('; ').find((part) => part.startsWith('loom-theme='));
  if (savedTheme) document.documentElement.dataset.theme = savedTheme.split('=')[1];
  syncThemeButtons();
  matchMedia('(prefers-color-scheme: light)').addEventListener('change', syncThemeButtons);
  themeButtons.forEach((button) => {
    button.addEventListener('click', () => saveTheme(currentTheme() === 'dark' ? 'light' : 'dark'));
  });

  function updateQuery(name, value) {
    const url = new URL(window.location.href);
    if (value === null || value === '') url.searchParams.delete(name);
    else url.searchParams.set(name, value);
    history.pushState({}, '', url);
    syncQueryControls();
  }

  function syncQueryControls() {
    const params = new URL(window.location.href).searchParams;
    document.querySelectorAll('[data-filter-name]').forEach((control) => {
      const selected = params.get(control.dataset.filterName) === control.dataset.filterValue;
      control.setAttribute('aria-pressed', String(selected));
      control.classList.toggle('is-active', selected);
    });
    document.querySelectorAll('[data-query-tab]').forEach((control) => {
      const name = control.dataset.queryName || 'tab';
      const selected = params.get(name) === control.dataset.queryTab;
      control.setAttribute('aria-selected', String(selected));
      control.classList.toggle('is-active', selected);
    });
  }

  window.addEventListener('popstate', syncQueryControls);
  syncQueryControls();

  document.addEventListener('click', (event) => {
    const filter = event.target.closest('[data-filter-name]');
    if (filter) {
      event.preventDefault();
      const selected = filter.getAttribute('aria-pressed') === 'true';
      updateQuery(filter.dataset.filterName, selected ? null : filter.dataset.filterValue);
      return;
    }
    const tab = event.target.closest('[data-query-tab]');
    if (tab) {
      const name = tab.dataset.queryName || 'tab';
      updateQuery(name, tab.dataset.queryTab);
    }
  });

  window.loomPoll = function poll(url, every, onData, immediate = true) {
    let timer = null;
    let stopped = false;
    let running = false;
    const delay = Math.max(1000, Number(every) || 5000);

    async function tick() {
      if (stopped || document.hidden || running) return;
      running = true;
      try {
        const response = await fetch(typeof url === 'function' ? url() : url, { headers: { Accept: 'application/json' } });
        if (!response.ok) throw new Error(`Poll failed: ${response.status}`);
        onData(await response.json());
      } catch (error) {
        // A later poll retries transient network failures.
        console.error(error);
      } finally {
        running = false;
      }
    }

    function schedule(runNow) {
      if (timer) clearInterval(timer);
      timer = null;
      if (!stopped && !document.hidden) {
        if (runNow) tick();
        timer = setInterval(tick, delay);
      }
    }

    const onVisibility = () => schedule(true);
    document.addEventListener('visibilitychange', onVisibility);
    schedule(immediate);
    return () => {
      stopped = true;
      if (timer) clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  };

  const thoughtToggle = document.querySelector('[data-thought-toggle]');
  thoughtToggle?.addEventListener('change', () => {
    document.querySelectorAll('[data-thought]').forEach((row) => { row.hidden = !thoughtToggle.checked; });
  });
  document.querySelectorAll('[data-ticket-tab]').forEach((tab) => {
    tab.addEventListener('click', (event) => {
      if (window.matchMedia('(max-width: 959px)').matches) {
        event.preventDefault();
        document.querySelectorAll('[data-pane]').forEach((pane) => {
          pane.hidden = pane.dataset.pane !== tab.dataset.ticketTab;
        });
        document.querySelectorAll('[data-ticket-tab]').forEach((item) => item.setAttribute('aria-current', String(item === tab)));
        updateQuery('tab', tab.dataset.ticketTab);
      }
    });
  });
  const initialTab = new URL(window.location.href).searchParams.get('tab') || 'transcript';
  if (window.matchMedia('(max-width: 959px)').matches) {
    document.querySelectorAll('[data-pane]').forEach((pane) => { pane.hidden = pane.dataset.pane !== initialTab; });
  }
  const liveRun = document.querySelector('.run-events[data-running="true"][data-attempt]');
  if (liveRun && liveRun.dataset.attempt) {
    let after = '';
    const ticketPath = window.location.pathname.split('/').slice(2).join('/');
    const eventsUrl = () => `/api/tickets/${ticketPath}/runs/${encodeURIComponent(liveRun.dataset.attempt)}${after ? `?after=${encodeURIComponent(after)}` : ''}`;
    const liveRow = liveRun.querySelector('.transcript-event.live');
    const labelOf = (event) => event.role === 'user' ? 'brief' : event.role === 'thinking' ? 'thought'
      : event.kind === 'tool_use' ? 'ran' : event.kind === 'tool_result' ? 'output'
      : event.role === 'runner' ? 'runner' : 'said';
    window.loomPoll(eventsUrl, 5000, (payload) => {
      (payload.events || []).forEach((event) => {
        const label = labelOf(event);
        const row = document.createElement('div');
        row.className = `transcript-event ${label}`;
        if (label === 'thought') {
          row.dataset.thought = '';
          row.hidden = thoughtToggle ? !thoughtToggle.checked : false;
        }
        const head = document.createElement('div'); head.className = 'tx-head';
        const name = document.createElement('span'); name.className = 'tx-label'; name.textContent = label;
        const at = document.createElement('span'); at.className = 'tx-at'; at.textContent = (event.ts || '').slice(11, 16);
        head.append(name, at);
        const content = document.createElement(label === 'said' || label === 'brief' ? 'p' : label === 'thought' ? 'em' : 'pre');
        if (content.tagName === 'PRE') content.className = label === 'runner' ? 'runner' : 'tool-block';
        content.textContent = event.text || '';
        row.append(head, content);
        liveRun.insertBefore(row, liveRow);
        after = event.ts || after;
      });
    });
  }

  // Global Last tick indicator: keep relative ages fresh locally while visible
  // and poll /api/status every 30s (plus immediate updates from /api/floor/live).
  const tickEls = Array.from(document.querySelectorAll('[data-tick-status]'));
  const VALID_TICK_STATES = new Set(['live', 'stale', 'error', 'pending']);
  const firstTick = tickEls[0];
  const tickState = {
    state: firstTick?.dataset.tickState || 'pending',
    refreshedAt: Number(firstTick?.dataset.tickRefreshedAt) || null,
    nextRefreshAt: Number(firstTick?.dataset.tickNextRefreshAt) || null,
    detail: firstTick?.getAttribute('title') || '',
  };

  function formatTickAge(seconds) {
    const whole = Math.max(0, Math.floor(seconds));
    if (whole < 60) return '<1m';
    if (whole < 3600) return `${Math.floor(whole / 60)}m`;
    if (whole < 86400) return `${Math.floor(whole / 3600)}h`;
    return `${Math.floor(whole / 86400)}d`;
  }

  function formatTickLabel(state, refreshedAt, nowSec) {
    if (state === 'error') return 'Error';
    if (state === 'pending') return 'Waiting';
    const hasStamp = Number.isFinite(refreshedAt) && refreshedAt > 0;
    if (state === 'stale') return hasStamp ? `Stale ${formatTickAge(nowSec - refreshedAt)}` : 'Stale';
    return hasStamp ? `${formatTickAge(nowSec - refreshedAt)} ago` : 'Live';
  }

  function renderTickElements() {
    if (tickEls.length === 0) return;
    const nowSec = Date.now() / 1000;
    const state = VALID_TICK_STATES.has(tickState.state) ? tickState.state : 'pending';
    const hasStamp = Number.isFinite(tickState.refreshedAt) && tickState.refreshedAt > 0;
    const hasNext = Number.isFinite(tickState.nextRefreshAt) && tickState.nextRefreshAt > 0;
    const label = formatTickLabel(state, tickState.refreshedAt, nowSec);
    const detail = tickState.detail || `Last tick: ${label}.`;
    const iso = hasStamp ? new Date(tickState.refreshedAt * 1000).toISOString().replace(/\.\d{3}Z$/, 'Z') : '';
    tickEls.forEach((el) => {
      el.dataset.tickState = state;
      el.dataset.tickRefreshedAt = hasStamp ? String(Math.floor(tickState.refreshedAt)) : '';
      el.dataset.tickNextRefreshAt = hasNext ? String(Math.floor(tickState.nextRefreshAt)) : '';
      el.setAttribute('title', detail);
      el.setAttribute('aria-label', `Last tick: ${label}. ${detail}`);
      const dot = el.querySelector('.status-dot');
      if (dot) dot.className = `status-dot status-dot--${state}`;
      const timeEl = el.querySelector('.tick-value, time');
      if (timeEl) {
        timeEl.textContent = label;
        if (iso) timeEl.setAttribute('datetime', iso);
        else timeEl.removeAttribute('datetime');
      }
    });
  }

  function applyTickStatus(payload) {
    if (!payload || typeof payload !== 'object' || tickEls.length === 0) return;
    if (VALID_TICK_STATES.has(payload.state)) tickState.state = payload.state;
    if ('ticket_refreshed_at' in payload) {
      const stamp = Number(payload.ticket_refreshed_at);
      tickState.refreshedAt = Number.isFinite(stamp) && stamp > 0 ? stamp : null;
    }
    if ('next_refresh_at' in payload) {
      const next = Number(payload.next_refresh_at);
      tickState.nextRefreshAt = Number.isFinite(next) && next > 0 ? next : null;
    }
    if (typeof payload.detail === 'string' && payload.detail) tickState.detail = payload.detail;
    renderTickElements();
  }

  if (tickEls.length > 0) {
    let ageTimer = null;
    const syncAgeTimer = (runNow) => {
      if (ageTimer) clearInterval(ageTimer);
      ageTimer = null;
      if (!document.hidden) {
        if (runNow) renderTickElements();
        ageTimer = setInterval(renderTickElements, 15000);
      }
    };
    document.addEventListener('visibilitychange', () => syncAgeTimer(true));
    syncAgeTimer(false);
    window.loomPoll('/api/status', 30000, applyTickStatus, false);
  }

  // The Floor (loom#2157): the lane strip and the Moving now rows are
  // swapped in from /api/floor/live, so a ticket that changes hands or stage
  // shows without a reload.
  const liveHost = document.querySelector('[data-live-url]');
  if (liveHost) {
    window.loomPoll(liveHost.dataset.liveUrl, 5000, (payload) => {
      ['lanes', 'moving'].forEach((name) => {
        const slot = document.querySelector(`[data-live="${name}"]`);
        // The fragments are the dashboard's own server-rendered HTML, every
        // ticket and lane value escaped (dashboard/floor_lanes.py).
        if (slot && typeof payload[name] === 'string' && slot.innerHTML !== payload[name]) {
          slot.innerHTML = payload[name]; // nosemgrep: elder-js-unescaped-html-sink
        }
      });
      if (payload.tick) applyTickStatus(payload.tick);
    }, false);
  }

  // Needs you (loom#1777): one-tap answers. The answer token and the
  // operator it answers as are kept in this browser only.
  const store = {
    get(name) { try { return localStorage.getItem(`loom-answer-${name}`) || ''; } catch (error) { return ''; } },
    set(name, value) { try { localStorage.setItem(`loom-answer-${name}`, value); } catch (error) { /* private mode */ } },
  };
  const bar = document.querySelector('[data-answer-mode]');
  const authForm = document.querySelector('[data-answer-auth]');
  if (authForm) {
    const who = authForm.querySelector('select[name="as"]');
    if (who && store.get('as')) who.value = store.get('as');
    authForm.addEventListener('submit', (event) => {
      event.preventDefault();
      const token = authForm.querySelector('input[name="token"]').value.trim();
      if (token) store.set('token', token);
      if (who) store.set('as', who.value);
      authForm.querySelector('input[name="token"]').value = '';
      authForm.querySelector('.answer-status').textContent = store.get('token')
        ? `Kept in this browser; answers post as ${store.get('as') || 'the operator'}.` : 'Enter the answer token.';
    });
  }

  function replaceCard(article, html) {
    if (!article || !html) return;
    const holder = document.createElement('div');
    // The card is the dashboard's own server-rendered HTML, every value in it
    // escaped (dashboard/needs_you.py card), never text a person typed here.
    holder.innerHTML = html; // nosemgrep: elder-js-unescaped-html-sink
    const fresh = holder.firstElementChild;
    if (fresh) article.replaceWith(fresh);
  }

  document.addEventListener('submit', async (event) => {
    const form = event.target.closest('[data-answer]');
    if (!form) return;
    event.preventDefault();
    const status = form.querySelector('.answer-status');
    const button = event.submitter;
    const field = form.querySelector('input[name="choice"]');
    const choice = button && button.name === 'choice' ? button.value : (field ? field.value : '');
    const mode = bar ? bar.dataset.answerMode : 'token';
    const headers = { 'Content-Type': 'application/json', Accept: 'application/json' };
    if (mode === 'token') {
      if (!store.get('token')) {
        status.textContent = 'Enter the answer token under "Answering from this browser" first.';
        if (bar) { bar.open = true; bar.scrollIntoView({ block: 'center' }); }
        return;
      }
      headers.Authorization = `Bearer ${store.get('token')}`;
    }
    form.querySelectorAll('button').forEach((item) => { item.disabled = true; });
    status.textContent = 'Posting...';
    try {
      const response = await fetch('/api/needs-you/answer', {
        method: 'POST', headers,
        body: JSON.stringify({ repo: form.dataset.repo, number: Number(form.dataset.number), choice,
          note: form.querySelector('input[name="note"]').value, as: store.get('as'),
          review_pr: form.dataset.reviewPr ? Number(form.dataset.reviewPr) : undefined,
          review_head: form.dataset.reviewHead || undefined,
          review_ask: form.dataset.reviewAsk || undefined }),
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(payload.error || `the answer failed (${response.status})`);
      if (payload.label_error) throw new Error(payload.label_error);
      if (form.dataset.reviewPr) {
        status.textContent = 'Decision recorded. The station will apply it.';
      } else {
        replaceCard(form.closest('article'), payload.card);
      }
    } catch (error) {
      status.textContent = error.message;
      form.querySelectorAll('button').forEach((item) => { item.disabled = false; });
    }
  });

  // A card whose ask is in a comment the refresh has not read is read now.
  document.querySelectorAll('[data-ask-read]').forEach(async (slot) => {
    try {
      const response = await fetch(slot.dataset.askRead, { headers: { Accept: 'application/json' } });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(payload.error || `the read failed (${response.status})`);
      replaceCard(slot.closest('article'), payload.card);
    } catch (error) {
      slot.textContent = `The ask is in a comment not read yet: ${error.message}`;
    }
  });
})();
