// Reports feature: preview the comparison report, print it, or download it.

export function setup(ctx) {
  const { registry, store, api, h, icon, button, ui, markdown } = ctx;
  const conversation = () => store.get().conversation;

  function downloadLink() {
    const link = h('a', { href: `/api/conversations/${conversation().id}/report?download=1`, download: '' });
    document.body.append(link);
    link.click();
    link.remove();
  }

  function print(content) {
    const root = document.getElementById('print-root');
    root.replaceChildren(content.cloneNode(true));
    document.body.classList.add('printing');
    const done = () => {
      document.body.classList.remove('printing');
      root.replaceChildren();
      window.removeEventListener('afterprint', done);
    };
    window.addEventListener('afterprint', done);
    window.print();
  }

  async function preview() {
    const current = conversation();
    if (!current?.context?.comparison) {
      ui.toast('Run a comparison first. The report describes the latest one.', { type: 'warn' });
      return;
    }
    const { markdown: text, filename } = await api.get(`/api/conversations/${current.id}/report`);
    const content = markdown(text);
    ui.dialog({
      title: 'Comparison report',
      description: `${filename}. It contains patient data: store and share it the way your organisation requires.`,
      size: 'wide',
      body: h('div', { class: 'report-view' }, content),
      actions: [
        { label: 'Print or save as PDF', icon: 'printer', variant: 'ghost', align: 'start', run: () => { print(content); return false; } },
        { label: 'Close', variant: 'ghost' },
        { label: 'Download (.md)', icon: 'download', variant: 'primary', run: () => { downloadLink(); return false; } },
      ],
    });
  }

  registry.panels.add({
    id: 'report', title: 'Report', order: 50, step: true,
    state: () => (conversation()?.context?.comparison ? 'active' : 'locked'),
    hint: () => 'Made on request from the latest comparison. Nothing is saved on the server.',
    render() {
      const ready = conversation()?.context?.comparison;
      if (!ready) return h('p', { class: 'small muted', style: { margin: 0 } }, 'Run a comparison first.');
      return h('div', { class: 'form-row' },
        button('Preview', { iconName: 'report', onClick: () => ctx.actions.attempt(preview) }),
        button('Download', { iconName: 'download', variant: 'ghost', onClick: downloadLink }));
    },
  });

  registry.commands.add({ id: 'report', description: 'Preview the comparison report', run: preview });
}
