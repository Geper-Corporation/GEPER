// The settings dialog. Its sections come from the registry; the core adds
// Appearance, Keyboard shortcuts and About.
import { clear, h, icon } from '../core/dom.js';
import { dialog } from '../core/ui.js';
import { currentTheme, setTheme } from './shell.js';

export function registerCoreSettings(ctx) {
  const { registry, store } = ctx;
  registry.settings.add({
    id: 'appearance', title: 'Appearance', order: 10,
    render() {
      const choices = [['system', 'Match system', 'monitor'], ['light', 'Light', 'sun'], ['dark', 'Dark', 'moon']];
      const group = h('div', { class: 'segmented', role: 'group', 'aria-label': 'Theme' });
      const draw = () => {
        clear(group);
        for (const [value, label, iconName] of choices) {
          group.append(h('button', {
            type: 'button', 'aria-pressed': String(currentTheme() === value),
            onClick: () => { setTheme(value); draw(); },
          }, icon(iconName, 15), label));
        }
      };
      draw();
      return h('div', { class: 'field' }, h('span', null, 'Theme'), group);
    },
  });
  registry.settings.add({
    id: 'shortcuts', title: 'Keyboard shortcuts', order: 80,
    render() {
      const rows = [
        ['Send the message', ['Enter']], ['New line', ['Shift', 'Enter']],
        ['Stop the answer', ['Esc']], ['New conversation', ['Ctrl', 'Shift', 'O']],
        ['Go to the message box', ['Ctrl', '/']], ['Commands', ['/']],
      ];
      return h('dl', { class: 'shortcut-list' }, rows.map(([label, keys]) => [
        h('dt', null, label), h('dd', null, keys.map((k) => h('kbd', null, k)))]));
    },
  });
  registry.settings.add({
    id: 'about', title: 'About', order: 90,
    render() {
      const app = store.get().app || {};
      return h('div', { class: 'field' },
        h('dl', { class: 'kv' }, h('dt', null, 'Version'), h('dd', null, `${app.name || 'SOMA-1'} ${app.version || ''}`),
          h('dt', null, 'Features'), h('dd', null, store.get().features.map((f) => f.title).join(', '))),
        h('p', { class: 'small muted' },
          'Conversations, patients and loaded files are kept only in this computer’s memory while SOMA runs. '
          + 'They are cleared when you sign out of GEPER, when the session ends, or when SOMA stops.'),
        h('p', { class: 'small muted' },
          'SOMA is a development prototype, not a validated diagnostic system. Its answers and comparisons need review '
          + 'by a qualified clinician.'));
    },
  });
}

export function openSettings(ctx, sectionId) {
  const sections = ctx.registry.settings.list();
  let current = sections.find((s) => s.id === sectionId) || sections[0];
  const nav = h('nav', { class: 'settings-nav', 'aria-label': 'Settings sections' });
  const panel = h('div', { class: 'settings-section' });
  const draw = () => {
    clear(nav);
    for (const section of sections) {
      nav.append(h('button', {
        type: 'button', 'aria-current': String(section === current), onClick: () => { current = section; draw(); },
      }, section.title));
    }
    clear(panel).append(h('h3', null, current.title));
    try {
      panel.append(current.render(ctx) || '');
    } catch (error) {
      console.error(error);
      panel.append(h('p', { class: 'panel-error' }, 'This section could not be shown.'));
    }
  };
  draw();
  const body = h('div', { class: 'settings' }, nav, panel);
  const { el } = dialog({ title: 'Settings', body, size: 'wide' });
  el.querySelector('.dialog-body').style.padding = '0';
}
