// System feature: model and GEPER health, the model chip, and choosing a model.

export function setup(ctx) {
  const { registry, store, api, h, icon, button, ui } = ctx;

  async function check() {
    try {
      store.set({ health: await api.get('/api/system/health') });
    } catch (error) {
      store.set({ health: { error: error.message } });
    }
  }
  check();
  setInterval(check, 30000);
  ctx.bus.on('health:check', check);
  window.addEventListener('focus', check);

  const modelState = (health) => {
    if (!health) return '';
    if (health.error || !health.model?.reachable) return 'error';
    return health.model.ok ? 'ok' : 'warn';
  };

  registry.statusItems.add({
    id: 'model', order: 10,
    render() {
      const health = store.get().health;
      const model = health?.model;
      return h('button', {
        type: 'button', class: 'chip', dataset: { state: modelState(health) },
        title: model?.message || health?.error || 'The language model SOMA uses',
        onClick: () => ctx.openSettings('model'),
      }, h('span', { class: 'dot' }), h('span', { class: 'chip-label' }, 'Model'), model?.model || 'checking');
    },
  });

  registry.banners.add({
    id: 'model', order: 10,
    render() {
      const health = store.get().health;
      if (!health || modelState(health) === 'ok') return null;
      const reachable = health.model?.reachable;
      const text = reachable
        ? `The model ${health.model.model} is not installed in Ollama, so SOMA cannot answer yet.`
        : 'Ollama is not running, so SOMA cannot answer. Start the Ollama app.';
      return h('div', { class: 'banner', dataset: { level: reachable ? 'warn' : 'error' }, role: 'status' },
        icon('alert', 18), h('p', null, text),
        reachable
          ? button('Choose a model', { size: 'sm', onClick: () => ctx.openSettings('model') })
          : button('Check again', { size: 'sm', onClick: check }));
    },
  });

  registry.settings.add({
    id: 'model', title: 'Language model', order: 20,
    render() {
      const health = store.get().health || {};
      const model = health.model || {};
      if (!model.reachable) {
        return h('div', { class: 'notice', dataset: { level: 'error' } }, icon('alert', 16),
          h('p', null, 'Ollama is not running. Start the Ollama app, then open this page again.'));
      }
      const select = h('select', { class: 'select', 'aria-label': 'Model' },
        model.models.map((name) => h('option', { value: name, selected: name === model.model }, name)));
      if (!model.models.includes(model.model)) select.prepend(h('option', { value: '', selected: true, disabled: true }, `${model.model} (not installed)`));
      const message = h('p', { class: 'small muted', role: 'status' },
        model.ok ? 'SOMA answers with this model.' : model.message);
      const save = button('Use this model', { variant: 'primary', onClick: async () => {
        if (!select.value) return;
        ui.setBusy(save, true);
        try {
          await api.put('/api/system/model', { model: select.value });
          await check();
          message.textContent = `SOMA now answers with ${select.value}. It stays chosen after a restart.`;
          ui.toast(`Using ${select.value}.`, { type: 'success' });
        } catch (error) {
          ctx.actions.showError(error);
        } finally {
          ui.setBusy(save, false);
        }
      } });
      return h('div', { class: 'field' },
        h('span', null, 'Model'), h('div', { class: 'form-row' }, select, save), message,
        h('small', null, 'Models that support tools can search ClinVar and read patient files during a conversation. Others can only converse.'));
    },
  });

  registry.settings.add({
    id: 'connections', title: 'Connections', order: 30,
    render() {
      const health = store.get().health || {};
      const geper = health.geper || {};
      const row = (label, ok, text) => [h('dt', null, label), h('dd', null,
        h('span', { class: `badge ${ok ? 'badge-ok' : 'badge-critical'}` }, h('span', { class: 'dot' }), ok ? 'Connected' : 'Not reachable'),
        text ? h('div', { class: 'tiny muted' }, text) : null)];
      return h('div', { class: 'field' },
        h('dl', { class: 'kv' },
          row('GEPER', geper.ok, geper.url),
          row('Ollama', health.model?.reachable, health.model?.reachable ? '' : health.model?.message),
          h('dt', null, 'GEPER knowledge'),
          h('dd', null, health.knowledge_base ? 'Loaded from geper_knowledge.md' : 'Not found. Answers about GEPER features rely on the repository tool only.')),
        h('small', null, 'Addresses come from SOMA_GEPER_URL and SOMA_OLLAMA_URL when SOMA starts.'),
        button('Check again', { size: 'sm', iconName: 'retry', onClick: check }));
    },
  });
}
