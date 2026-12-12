// The app shell: conversations sidebar, top bar, banners, and the case sheet.
// It draws whatever features registered; it knows no feature by name.
import { button, clear, h, icon, iconButton } from '../core/dom.js';
import { confirmDialog, format, menu } from '../core/ui.js';
import { openSettings } from './settings.js';

const MARK = '/static/img/soma-mark.webp';

export function brandMark(className = 'brand-mark') {
  return h('span', { class: className, 'aria-hidden': 'true' }, h('img', { src: MARK, alt: '', draggable: 'false' }));
}

export function mountShell(ctx, root) {
  const { store, registry, actions, bus } = ctx;
  const narrow = window.matchMedia('(max-width: 1180px)');
  actions.setUi({ panel: !narrow.matches, sidebar: false });

  const list = h('nav', { class: 'conversation-list', 'aria-label': 'Conversations' });
  const searchInput = h('input', { type: 'search', placeholder: 'Search conversations', 'aria-label': 'Search conversations' });
  const accountHost = h('div');
  const sidebar = h('aside', { class: 'sidebar', 'aria-label': 'Conversations' },
    h('div', { class: 'brand' }, brandMark(),
      h('div', null, h('span', { class: 'brand-name' }, store.get().app?.name || 'SOMA-1'),
        h('span', { class: 'brand-sub' }, 'Genomics assistant for GEPER'))),
    h('div', { class: 'sidebar-actions' },
      button('New conversation', { variant: 'primary', iconName: 'plus', onClick: () => actions.attempt(() => actions.newConversation()) }),
      h('label', { class: 'search' }, icon('search', 16), searchInput)),
    list,
    h('div', { class: 'sidebar-foot' }, accountHost,
      h('div', { class: 'foot-row' },
        button('Settings', { variant: 'ghost', iconName: 'sliders', onClick: () => openSettings(ctx) }),
        themeButton())));

  const titleHost = h('div', { class: 'topbar-title' });
  const statusHost = h('div', { class: 'status-items' });
  const panelToggle = iconButton('panel-right', 'Show or hide the case sheet', {
    onClick: () => actions.setUi({ panel: !store.get().ui.panel }),
  });
  const topbar = h('header', { class: 'topbar' },
    iconButton('menu', 'Show conversations', { class: 'icon-btn menu-toggle', onClick: () => actions.setUi({ sidebar: true }) }),
    titleHost, statusHost, panelToggle);
  const bannerHost = h('div', { class: 'banner-host' });
  const threadHost = h('div', { class: 'thread-host', style: { display: 'contents' } });
  const main = h('main', { class: 'main' }, topbar, bannerHost, threadHost);

  const panelTitle = h('h2', null, 'Case');
  const panelBody = h('div', { class: 'casepanel-body' });
  const casepanel = h('aside', { class: 'casepanel', 'aria-label': 'Case sheet' },
    h('div', { class: 'casepanel-head' }, panelTitle,
      iconButton('x', 'Close the case sheet', { class: 'icon-btn panel-close', onClick: () => actions.setUi({ panel: false }) })),
    panelBody);
  const scrim = h('div', { class: 'scrim', onClick: () => actions.setUi({ sidebar: false, panel: narrow.matches ? false : store.get().ui.panel }) });
  const app = h('div', { class: 'app' }, sidebar, main, casepanel, scrim);
  clear(root).append(app);
  root.classList.remove('boot');
  root.removeAttribute('aria-busy');

  // ----- sidebar list -----
  function drawList() {
    const { conversations, conversation } = store.get();
    const query = searchInput.value.trim().toLowerCase();
    const shown = conversations.filter((c) => !query || c.title.toLowerCase().includes(query) || (c.patient_id || '').includes(query));
    clear(list);
    if (!shown.length) {
      list.append(h('p', { class: 'conv-empty' }, query ? 'No conversation matches.' : 'No conversations yet.'));
      return;
    }
    let group = null;
    for (const item of shown) {
      const label = format.day(item.updated);
      if (label !== group) { group = label; list.append(h('div', { class: 'conv-group' }, label)); }
      list.append(conversationItem(item, item.id === conversation?.id));
    }
  }

  function conversationItem(item, current) {
    const more = iconButton('chevron-down', 'Conversation options', { size: 'sm' });
    more.addEventListener('click', (event) => {
      event.stopPropagation();
      menu(more, [
        { label: 'Rename', icon: 'pencil', run: () => bus.emit('title:edit', item.id) },
        { label: 'Delete', icon: 'trash', danger: true, run: () => removeConversation(item) },
      ]);
    });
    return h('div', { class: 'conv-item', 'aria-current': current ? 'true' : 'false' },
      h('button', { type: 'button', class: 'conv-main', onClick: () => actions.attempt(() => actions.openConversation(item.id)) },
        h('span', { class: 'conv-title' }, item.title),
        h('span', { class: 'conv-meta' },
          item.patient_id ? [icon('helix', 12), h('span', { class: 'mono' },
            item.patient_mrn ? `MRN ${item.patient_mrn}` : format.shortId(item.patient_id))] : null,
          h('span', null, format.time(item.updated)))),
      item.busy ? h('span', { class: 'conv-working', title: 'SOMA is answering' }) : null,
      more);
  }

  async function removeConversation(item) {
    const ok = await confirmDialog({
      title: 'Delete this conversation?',
      message: `"${item.title}" and everything loaded in it will be removed from SOMA's memory. This cannot be undone.`,
      confirmLabel: 'Delete', danger: true,
    });
    if (ok) await actions.attempt(() => actions.deleteConversation(item.id));
  }

  searchInput.addEventListener('input', drawList);
  store.watch((s) => [s.conversations, s.conversation?.id], drawList);
  drawList();

  // ----- title -----
  function drawTitle() {
    const conversation = store.get().conversation;
    clear(titleHost);
    if (!conversation) return;
    titleHost.append(h('button', {
      type: 'button', class: 'title-button', title: 'Rename', onClick: () => editTitle(conversation.id),
    }, conversation.title));
  }
  function editTitle(id) {
    const conversation = store.get().conversation;
    if (!conversation || conversation.id !== id) {
      actions.attempt(async () => { await actions.openConversation(id); editTitle(id); });
      return;
    }
    const input = h('input', { class: 'input title-input', value: conversation.title, 'aria-label': 'Conversation name', maxlength: 80 });
    let done = false;
    const finish = async (save) => {
      if (done) return;
      done = true;
      const title = input.value.trim();
      if (save && title && title !== conversation.title) await actions.attempt(() => actions.renameConversation(id, title));
      drawTitle();
    };
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') finish(true);
      if (e.key === 'Escape') finish(false);
    });
    input.addEventListener('blur', () => finish(true));
    clear(titleHost).append(input);
    input.select();
  }
  bus.on('title:edit', editTitle);
  store.watch((s) => [s.conversation?.id, s.conversation?.title], drawTitle);
  drawTitle();

  // ----- registered pieces -----
  const drawSlot = (host, slot) => () => {
    clear(host);
    for (const item of slot.list()) {
      try {
        const node = item.render(ctx);
        if (node) host.append(node);
      } catch (error) {
        console.error(`${slot.name} "${item.id}" failed to draw`, error);
      }
    }
  };
  const drawStatus = drawSlot(statusHost, registry.statusItems);
  const drawAccount = drawSlot(accountHost, registry.accountItems);
  const drawBanners = drawSlot(bannerHost, registry.banners);
  const drawPanels = () => drawCasePanels(ctx, panelBody, panelTitle);
  for (const [slot, draw] of [[registry.statusItems, drawStatus], [registry.accountItems, drawAccount],
    [registry.banners, drawBanners], [registry.panels, drawPanels]]) {
    slot.onChange(draw);
    draw();
  }
  store.watch((s) => [s.status, s.health], () => { drawStatus(); drawAccount(); drawBanners(); });
  store.watch((s) => [s.status, s.conversation?.id, s.conversation?.context, s.busy, s.view], drawPanels);

  // ----- drawers -----
  store.watch((s) => [s.ui.panel, s.ui.sidebar], ([panel, side]) => {
    app.dataset.panel = panel ? 'open' : 'closed';
    app.dataset.sidebar = side ? 'open' : 'closed';
    panelToggle.setAttribute('aria-pressed', String(panel));
  });
  app.dataset.panel = store.get().ui.panel ? 'open' : 'closed';
  app.dataset.sidebar = 'closed';
  narrow.addEventListener('change', (e) => actions.setUi({ panel: !e.matches }));

  // ----- shortcuts -----
  document.addEventListener('keydown', (event) => {
    const mod = event.ctrlKey || event.metaKey;
    if (mod && event.shiftKey && event.key.toLowerCase() === 'o') {
      event.preventDefault();
      actions.attempt(() => actions.newConversation());
    } else if (mod && event.key === '/') {
      event.preventDefault();
      bus.emit('composer:focus');
    } else if (event.key === 'Escape' && (store.get().ui.sidebar || (narrow.matches && store.get().ui.panel))) {
      actions.setUi({ sidebar: false, panel: narrow.matches ? false : store.get().ui.panel });
    }
  });

  return { threadHost };
}

function drawCasePanels(ctx, body, title) {
  const conversation = ctx.store.get().conversation;
  const patient = conversation?.context?.patient;
  title.textContent = patient ? `Case ${patient.mrn ? `MRN ${patient.mrn}` : format.shortId(patient.id)}` : 'Case';
  const focused = document.activeElement && body.contains(document.activeElement) ? document.activeElement : null;
  const keep = focused?.dataset?.keep;
  const values = {};
  body.querySelectorAll('[data-keep]').forEach((el) => { values[el.dataset.keep] = el.value; });
  clear(body);
  let step = 0;
  for (const panel of ctx.registry.panels.list()) {
    let content;
    try {
      content = panel.render(ctx);
    } catch (error) {
      console.error(`Panel "${panel.id}" failed to draw`, error);
      content = h('p', { class: 'panel-error' }, 'This section could not be shown.');
    }
    if (!content) continue;
    if (panel.step) {
      step += 1;
      const state = panel.state ? panel.state(ctx) : 'active';
      body.append(h('section', { class: 'step', dataset: { state, panel: panel.id }, 'aria-label': panel.title },
        h('span', { class: 'step-marker', 'aria-hidden': 'true' }, state === 'done' ? icon('check', 13) : String(step)),
        h('h3', { class: 'step-title' }, panel.title),
        panel.hint ? h('p', { class: 'step-hint' }, panel.hint(ctx)) : null,
        h('div', { class: 'step-content' }, content)));
    } else {
      body.append(h('section', { class: 'panel-plain', dataset: { panel: panel.id } }, content));
    }
  }
  // Keep what someone was typing when the sheet redraws.
  body.querySelectorAll('[data-keep]').forEach((el) => {
    if (values[el.dataset.keep] !== undefined && !el.value) el.value = values[el.dataset.keep];
    if (el.dataset.keep === keep) el.focus();
  });
}

function themeButton() {
  const order = ['system', 'light', 'dark'];
  const icons = { system: 'monitor', light: 'sun', dark: 'moon' };
  const labels = { system: 'Theme: match the system', light: 'Theme: light', dark: 'Theme: dark' };
  const btn = iconButton(icons[currentTheme()], labels[currentTheme()]);
  btn.addEventListener('click', () => {
    const next = order[(order.indexOf(currentTheme()) + 1) % order.length];
    setTheme(next);
    btn.replaceChildren(icon(icons[next], 18));
    btn.title = labels[next];
    btn.setAttribute('aria-label', labels[next]);
  });
  return btn;
}

export function currentTheme() {
  try { return localStorage.getItem('soma-theme') || 'system'; } catch { return 'system'; }
}

export function setTheme(choice) {
  try { localStorage.setItem('soma-theme', choice); } catch { /* storage blocked */ }
  const dark = choice === 'dark' || (choice === 'system' && window.matchMedia('(prefers-color-scheme: dark)').matches);
  document.documentElement.dataset.theme = dark ? 'dark' : 'light';
}

window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', () => {
  if (currentTheme() === 'system') setTheme('system');
});
