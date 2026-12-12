// Files feature: load a VCF into the conversation by choosing, dropping or attaching it.

const ACCEPTED = /\.vcf(\.gz)?$/i;

export function setup(ctx) {
  const { registry, store, api, actions, h, icon, button, ui } = ctx;
  const conversation = () => store.get().conversation;
  const picker = h('input', { type: 'file', accept: '.vcf,.gz,.vcf.gz', hidden: true });
  document.body.append(picker);
  let assemblyChoice = '';

  picker.addEventListener('change', () => {
    const file = picker.files[0];
    picker.value = '';
    if (file) upload(file);
  });
  const pick = () => picker.click();

  async function upload(file) {
    const current = conversation();
    if (!current) return;
    if (!ACCEPTED.test(file.name)) {
      ui.toast(`${file.name} is not a VCF. Choose a .vcf or .vcf.gz file.`, { type: 'warn' });
      return;
    }
    if (store.get().view.upload) {
      ui.toast('A file is still loading. Wait for it to finish.', { type: 'warn' });
      return;
    }
    actions.setUi({ panel: true });
    ctx.setView({ upload: { name: file.name, progress: 0 } });
    try {
      const query = assemblyChoice ? `?assembly=${encodeURIComponent(assemblyChoice)}` : '';
      const result = await api.upload(`/api/conversations/${current.id}/file`, file, {
        query, onProgress: (progress) => ctx.setView({ upload: { name: file.name, progress } }),
      });
      if (store.get().conversation?.id === current.id) actions.applyConversation(result);
      const loaded = result.conversation.context.file;
      ui.toast(`Loaded ${loaded.name}: ${ui.format.plural(loaded.variants, 'variant')} on ${loaded.assembly}.`, { type: 'success' });
    } catch (error) {
      actions.showError(error);
    } finally {
      ctx.setView({ upload: null });
    }
  }

  async function remove() {
    const current = conversation();
    await actions.attempt(async () => actions.applyConversation(await api.del(`/api/conversations/${current.id}/file`)));
  }

  registry.composerActions.add({ id: 'attach', icon: 'paperclip', label: 'Load a VCF file', order: 10, run: pick });
  registry.dropHandlers.add({ id: 'vcf', accepts: (file) => ACCEPTED.test(file.name), handle: (_, file) => upload(file) });
  registry.commands.add({ id: 'upload', description: 'Load a VCF file from this computer', run: pick });

  function fileCard(file, removable) {
    const skipped = file.skipped;
    const notes = [
      skipped.unsupported && ui.format.plural(skipped.unsupported, 'unsupported allele'),
      skipped.other_contigs && `${ui.format.number(skipped.other_contigs)} on other contigs`,
      skipped.not_called && `${ui.format.number(skipped.not_called)} not called in the sample`,
    ].filter(Boolean);
    return h('div', { class: 'file-card' },
      h('div', { class: 'file-name' }, icon('file', 16), h('span', { title: file.name }, file.name),
        removable ? ctx.iconButton('x', 'Remove the file', { size: 'sm', onClick: remove }) : null),
      h('div', { class: 'stat-line' },
        h('span', { class: 'badge badge-accent num' }, ui.format.plural(file.variants, 'variant')),
        h('span', { class: 'badge' }, file.assembly),
        file.sample ? h('span', { class: 'badge', title: 'Sample column' }, file.sample) : null),
      notes.length ? h('p', { class: 'tiny muted', style: { margin: 0 } }, `Not read: ${notes.join(', ')}.`) : null,
      h('div', { class: 'tiny muted' }, ui.idPill(file.sha256, { size: 12, label: 'SHA-256 ' })));
  }

  registry.panels.add({
    id: 'file', title: 'Load the VCF file', order: 30, step: true,
    state: () => (conversation()?.context?.file ? 'done' : 'active'),
    hint: () => (conversation()?.context?.file ? null : 'The file is read on this computer and never sent to GEPER.'),
    render() {
      const busy = store.get().view.upload;
      if (busy) {
        return h('div', { class: 'file-card' },
          h('div', { class: 'file-name' }, icon('upload', 16), h('span', null, busy.name)),
          h('div', { class: 'progress', role: 'progressbar', 'aria-valuenow': Math.round(busy.progress * 100), 'aria-valuemin': 0, 'aria-valuemax': 100 },
            h('i', { style: { width: `${Math.max(4, busy.progress * 100)}%` } })),
          h('p', { class: 'tiny muted', style: { margin: 0 } }, busy.progress >= 1 ? 'Reading the variants' : 'Loading'));
      }
      const file = conversation()?.context?.file;
      if (file) return fileCard(file, true);
      const zone = h('button', { type: 'button', class: 'dropzone', onClick: pick },
        icon('upload', 22), h('strong', null, 'Choose a VCF file'), h('span', null, 'or drop it here. .vcf or .vcf.gz'));
      zone.addEventListener('dragover', (e) => { e.preventDefault(); zone.dataset.over = 'true'; });
      zone.addEventListener('dragleave', () => { zone.dataset.over = 'false'; });
      zone.addEventListener('drop', (e) => {
        e.preventDefault();
        e.stopPropagation();
        zone.dataset.over = 'false';
        if (e.dataTransfer.files[0]) upload(e.dataTransfer.files[0]);
      });
      const assembly = h('select', { class: 'select', 'aria-label': 'Genome assembly' },
        [['', 'Read the assembly from the file'], ['GRCh38', 'GRCh38'], ['GRCh37', 'GRCh37']]
          .map(([value, label]) => h('option', { value, selected: value === assemblyChoice }, label)));
      assembly.addEventListener('change', () => { assemblyChoice = assembly.value; });
      return [zone, h('label', { class: 'field' }, h('span', { class: 'small' }, 'Genome assembly'), assembly)];
    },
  });

  registry.renderers.set('file', (part) => h('div', { class: 'event-card' },
    h('div', { class: 'event-head' }, h('span', { class: 'event-icon' }, icon('file', 16)),
      h('span', { class: 'event-title' }, h('strong', null, 'File loaded'), h('span', null, 'Read on this computer; not sent to GEPER'))),
    h('div', { class: 'event-body' }, fileCard(part.data, false))));
}
