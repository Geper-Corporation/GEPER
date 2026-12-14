// Starts the page: builds the shared context, loads every enabled feature's
// module from the server's manifest, then draws the shell and the thread.
import { api, onSessionReset } from './core/api.js';
import { button, h, icon, iconButton } from './core/dom.js';
import { inline, renderMarkdown } from './core/markdown.js';
import { createRegistry } from './core/registry.js';
import { createBus, createStore } from './core/store.js';
import * as ui from './core/ui.js';
import { applyAccess } from './app/access.js';
import { createActions } from './app/actions.js';
import { mountChat, registerCoreRenderers } from './app/chat.js';
import { registerCoreSettings, openSettings } from './app/settings.js';
import { mountShell } from './app/shell.js';

function registerCore(ctx) {
  registerCoreRenderers(ctx);
  registerCoreSettings(ctx);
  const { registry, bus, actions } = ctx;
  const ask = (text) => () => bus.emit('composer:fill', text);
  registry.suggestions.add({ id: 'gene', icon: 'helix', order: 50, title: 'Ask about a gene',
    text: 'What a gene does, and which conditions it is linked to.', run: ask('What is known about the BRCA2 gene and the conditions linked to it?') });
  if (ctx.store.get().app.local_only) {
    // Hospital mode: only the local ClinVar copy, and no GitHub.
    registry.suggestions.add({ id: 'clinvar', icon: 'database', order: 60, title: 'Look up a gene in local ClinVar',
      text: 'Search the local ClinVar copy by accession or gene.', run: ask('Search the local ClinVar copy for BRCA2.') });
  } else {
    registry.suggestions.add({ id: 'clinvar', icon: 'database', order: 60, title: 'Look up a variant in ClinVar',
      text: 'Search ClinVar by rsID, accession or gene.', run: ask('Search ClinVar for rs6025.') });
    registry.suggestions.add({ id: 'code', icon: 'code', order: 70, title: 'Explore the GEPER code',
      text: 'Read the GEPER repository, with line-level citations.', run: ask('Explain the repository architecture of GEPER.') });
  }
  registry.commands.add({ id: 'new', description: 'Start a new conversation', run: () => actions.newConversation() });
  registry.commands.add({ id: 'settings', description: 'Open settings', run: (c) => openSettings(c) });
  registry.commands.add({
    id: 'help', description: 'List the commands',
    run: (c) => ui.dialog({
      title: 'Commands',
      body: h('dl', { class: 'shortcut-list' }, c.registry.commands.list().map((cmd) => [
        h('dt', null, h('code', null, `/${cmd.id}`), cmd.usage ? ` ${cmd.usage}` : ''), h('dd', { class: 'muted' }, cmd.description)])),
    }),
  });
}

async function loadFeatures(ctx, features) {
  for (const feature of features) {
    if (!feature.ui) continue;
    try {
      const module = await import(feature.ui);
      await module.setup?.(ctx, feature);
    } catch (error) {
      console.error(`Feature "${feature.id}" did not load`, error);
      ui.toast(`The ${feature.title} feature did not load, so it is switched off for now.`, { type: 'warn' });
    }
  }
}

async function start() {
  const root = document.getElementById('app');
  let boot;
  try {
    boot = await api.get('/api/bootstrap');
  } catch (error) {
    root.replaceChildren(h('p', { class: 'boot-error' }, error.message));
    return;
  }
  const store = createStore({
    app: boot.app, access: boot.access || null, features: boot.features, status: boot.status, health: null,
    conversations: boot.conversations, conversation: null, busy: false, ui: {},
    view: {},  // short-lived interface state that features share, such as upload progress
  });
  const ctx = {
    api, store, bus: createBus(), registry: createRegistry(),
    h, icon, button, iconButton, markdown: renderMarkdown, inline, ui,
  };
  ctx.actions = createActions(ctx);
  ctx.openSettings = (sectionId) => openSettings(ctx, sectionId);
  ctx.setView = (patch) => store.set((s) => ({ view: { ...s.view, ...patch } }));
  document.title = boot.app.name;

  registerCore(ctx);
  await loadFeatures(ctx, boot.features);
  applyAccess(ctx, boot.access);
  const { threadHost } = mountShell(ctx, root);
  mountChat(ctx, threadHost);
  await ctx.actions.attempt(() => ctx.actions.openConversation(boot.current));
  ctx.bus.emit('app:ready');

  let resetting = false;
  onSessionReset(async () => {
    if (resetting) return;
    resetting = true;
    await ctx.actions.attempt(() => ctx.actions.reloadAfterReset());
    resetting = false;
  });
  window.addEventListener('unhandledrejection', (event) => {
    console.error(event.reason);
    ctx.actions.showError(event.reason);
  });
  window.soma = ctx;  // for debugging in the browser console
}

start();
