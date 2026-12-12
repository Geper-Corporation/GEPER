// Comparison feature: run the comparison and draw its result in the thread.
// The comparison itself is done by SOMA's program code on the server.

const VERDICTS = {
  concordant: { label: 'Concordant', icon: 'check' },
  differences: { label: 'Differences found', icon: 'alert' },
  incomplete: { label: 'Incomplete: not everything could be checked', icon: 'info' },
  not_comparable: { label: 'Not comparable: different genome assemblies', icon: 'x' },
};
const KINDS = [
  ['matched', 'In both'],
  ['only_upload', 'Only in your file'],
  ['only_backend', 'Only in GEPER'],
  ['not_assessed', 'Not assessed by GEPER'],
];
const PAGE = 100;

export function setup(ctx) {
  const { registry, store, api, actions, bus, h, icon, button, ui } = ctx;
  const conversation = () => store.get().conversation;

  async function run(reportId) {
    const current = conversation();
    if (!current) return;
    ctx.setView({ comparing: true });
    try {
      const result = await api.post(`/api/conversations/${current.id}/compare`, { report_id: reportId || null });
      actions.applyConversation(result);
      const last = result.conversation.messages.at(-1);
      requestAnimationFrame(() => bus.emit('thread:scroll-to', last.id));
    } catch (error) {
      actions.showError(error);
    } finally {
      ctx.setView({ comparing: false });
    }
  }

  function lastComparison() {
    const messages = conversation()?.messages || [];
    for (let i = messages.length - 1; i >= 0; i -= 1) {
      const part = messages[i].parts.find((p) => p.type === 'comparison');
      if (part) return { message: messages[i], data: part.data };
    }
    return null;
  }

  registry.panels.add({
    id: 'compare', title: 'Compare with GEPER', order: 40, step: true,
    state() {
      const context = conversation()?.context || {};
      if (context.comparison) return 'done';
      return context.patient && context.file ? 'active' : 'locked';
    },
    hint: () => 'Only analyses whose reports are approved or released are used.',
    render() {
      const context = conversation()?.context || {};
      const signedIn = store.get().status?.geper?.signed_in;
      const ready = Boolean(signedIn && context.patient && context.file);
      const checklist = h('ul', { class: 'checklist' },
        [['Signed in to GEPER', signedIn], ['Patient chosen', context.patient], ['VCF loaded', context.file]]
          .map(([label, done]) => h('li', { dataset: { done: String(Boolean(done)) } }, icon(done ? 'check' : 'dot', 15), label)));
      const reportInput = h('input', { class: 'input mono', placeholder: 'Signed report UUID', dataset: { keep: 'report-id' }, spellcheck: 'false', autocomplete: 'off' });
      const go = button('Compare with GEPER', { variant: 'primary', iconName: 'compare', class: 'btn btn-primary btn-block', disabled: !ready });
      if (store.get().view.comparing) ui.setBusy(go, true);
      go.addEventListener('click', () => run(reportInput.value.trim()));
      const latest = lastComparison();
      return [
        ready ? null : checklist,
        go,
        h('details', { class: 'more' }, h('summary', null, icon('chevron-right', 14), 'Use one signed report instead'),
          h('div', null, reportInput,
            h('small', { class: 'muted' }, 'Adds gene and classification from that signed report. Ask GEPER for the report id.'))),
        latest ? latestSummary(latest) : null,
      ];
    },
  });

  function latestSummary({ message, data }) {
    return h('div', { class: 'file-card' },
      h('div', { class: 'small', style: { fontWeight: 600 } }, 'Latest result'),
      data.analyses.length
        ? data.analyses.map((a) => verdictBadge(a.verdict))
        : h('span', { class: 'small muted' }, 'Nothing was compared.'),
      button('Show the result', { size: 'sm', variant: 'ghost', onClick: () => bus.emit('thread:scroll-to', message.id) }));
  }

  function verdictBadge(verdict) {
    const info = VERDICTS[verdict];
    return h('span', { class: 'verdict-badge', dataset: { verdict } }, icon(info.icon, 16), info.label);
  }

  // ----- the result card -----
  registry.renderers.set('comparison', (part) => {
    const data = part.data;
    const report = registry.commands.get('report');
    const head = h('div', { class: 'cmp-head' },
      h('span', { class: 'event-icon' }, icon('compare', 16)),
      h('div', null,
        h('h3', null, 'Comparison with GEPER'),
        h('p', null, `${data.file.name} (${ui.format.plural(data.file.variants, 'variant')}) for patient `,
          h('span', { class: 'mono' }, ui.format.shortId(data.patient_id)),
          data.report_id ? [', signed report ', h('span', { class: 'mono' }, ui.format.shortId(data.report_id))] : null)),
      h('span', { class: 'spacer' }),
      report ? button('Report', { size: 'sm', iconName: 'report', onClick: () => actions.attempt(() => report.run(ctx, '')) }) : null);

    const sections = data.analyses.map(analysisSection);
    if (!data.analyses.length) {
      sections.push(h('div', { class: 'cmp-analysis' }, h('div', { class: 'notice', dataset: { level: 'warning' } }, icon('alert', 16),
        h('p', null, 'Nothing was compared: GEPER has no reviewed analysis for this patient yet.'))));
    }
    const withheld = data.withheld.length ? h('div', { class: 'withheld' },
      h('div', { class: 'small', style: { fontWeight: 600 } }, 'Withheld until reviewed'),
      data.withheld.map((w) => h('div', { class: 'withheld-item' }, icon('lock', 15),
        h('span', null, 'Analysis ', h('span', { class: 'mono' }, ui.format.shortId(w.interpretation_id)),
          ` (${w.report_states.join(', ') || 'no report'}). ${w.reason}`)))) : null;
    return h('div', { class: 'cmp' }, head, sections, withheld,
      h('div', { class: 'cmp-foot' }, icon('shield', 15), h('p', null, data.disclaimer)));
  });

  function analysisSection(analysis) {
    const meta = h('dl', { class: 'kv' },
      h('dt', null, 'Analysis'), h('dd', null, ui.idPill(analysis.interpretation_id, { size: 12 })),
      h('dt', null, 'Compared with'), h('dd', null, analysis.source),
      h('dt', null, 'Report'), h('dd', null, analysis.report_states.join(', ')),
      h('dt', null, 'Assembly'), h('dd', null, analysis.assembly));
    const section = h('section', { class: 'cmp-analysis' }, h('div', { class: 'verdict' }, verdictBadge(analysis.verdict)), meta);
    if (analysis.verdict === 'not_comparable') {
      section.append(h('div', { class: 'notice', dataset: { level: 'error' } }, icon('alert', 16),
        h('p', null, `GEPER’s analysis uses ${analysis.assembly} and your file another assembly, so no variants were compared.`)));
    } else {
      section.append(variantExplorer(analysis));
    }
    for (const warning of analysis.warnings) {
      section.append(h('div', { class: 'notice', dataset: { level: 'warning' } }, icon('alert', 16), h('p', null, warning)));
    }
    if (analysis.limitations.length) {
      section.append(h('details', { class: 'more limits' }, h('summary', null, icon('chevron-right', 14), 'GEPER’s stated limitations'),
        h('div', null, h('ul', null, analysis.limitations.map((l) => h('li', null, l))))));
    }
    return section;
  }

  function variantExplorer(analysis) {
    const counts = analysis.counts;
    const total = KINDS.reduce((sum, [kind]) => sum + counts[kind], 0);
    let kind = KINDS.map(([k]) => k).find((k) => k !== 'matched' && counts[k]) || 'matched';
    let filter = '';
    let shown = PAGE;
    const tiles = h('div', { class: 'tiles', role: 'group', 'aria-label': 'Variant counts' });
    const bar = h('div', { class: 'share-bar', role: 'img', 'aria-label': KINDS.map(([k, l]) => `${l}: ${counts[k]}`).join(', ') },
      KINDS.filter(([k]) => counts[k]).map(([k, label]) => h('i', {
        dataset: { kind: k }, title: `${label}: ${ui.format.number(counts[k])}`, style: { flexGrow: String(counts[k]) },
      })));
    const search = h('input', { type: 'search', placeholder: 'Filter by chromosome, position, allele or gene', 'aria-label': 'Filter variants' });
    const copy = ctx.iconButton('copy', 'Copy these rows as a table', { size: 'sm' });
    const tableHost = h('div');
    const more = h('div', { class: 'vtable-more' });

    function rows() {
      const list = analysis.variants[kind];
      const query = filter.toLowerCase();
      return list.rows.filter((r) => !query || [r.chrom, r.pos, r.ref, r.alt, r.gene, r.classification]
        .some((v) => v !== null && v !== undefined && String(v).toLowerCase().includes(query)));
    }
    function draw() {
      ui.clear(tiles);
      for (const [k, label] of KINDS) {
        tiles.append(h('button', {
          type: 'button', class: 'tile', dataset: { kind: k }, 'aria-pressed': String(k === kind),
          onClick: () => { kind = k; shown = PAGE; draw(); },
        }, h('b', null, ui.format.number(counts[k])), h('span', null, label)));
      }
      const list = analysis.variants[kind];
      const visible = rows();
      const withDetails = visible.some((r) => r.gene || r.classification);
      ui.clear(tableHost);
      if (!visible.length) {
        tableHost.append(h('div', { class: 'vtable-wrap' }, h('p', { class: 'vtable-empty' },
          list.total ? 'No variant matches the filter.' : 'None.')));
      } else {
        const head = ['Chrom', 'Position', 'REF', 'ALT', ...(withDetails ? ['Gene', 'GEPER classification'] : [])];
        tableHost.append(h('div', { class: 'vtable-wrap' }, h('table', { class: 'vtable' },
          h('thead', null, h('tr', null, head.map((c) => h('th', { scope: 'col' }, c)))),
          h('tbody', null, visible.slice(0, shown).map((r) => h('tr', null,
            h('td', { class: 'mono' }, r.chrom),
            h('td', { class: 'mono num' }, ui.format.number(r.pos)),
            h('td', { class: 'mono allele', title: r.ref }, r.ref),
            h('td', { class: 'mono allele', title: r.alt }, r.alt),
            withDetails ? [h('td', null, r.gene || '–'), h('td', null, r.classification || '–')] : null))))));
      }
      ui.clear(more);
      const notes = [];
      if (visible.length > shown) notes.push(`Showing ${ui.format.number(shown)} of ${ui.format.number(visible.length)}.`);
      if (list.truncated) notes.push(`Only the first ${ui.format.number(list.rows.length)} of ${ui.format.number(list.total)} are listed here; the report has all of them.`);
      more.append(h('span', null, notes.join(' ')));
      if (visible.length > shown) more.append(button('Show more', { size: 'sm', variant: 'ghost', onClick: () => { shown += PAGE; draw(); } }));
    }
    search.addEventListener('input', () => { filter = search.value.trim(); shown = PAGE; draw(); });
    copy.addEventListener('click', () => {
      const lines = [['chrom', 'pos', 'ref', 'alt', 'gene', 'classification'].join('\t'),
        ...rows().map((r) => [r.chrom, r.pos, r.ref, r.alt, r.gene || '', r.classification || ''].join('\t'))];
      ui.copyText(lines.join('\n'));
    });
    draw();
    return h('div', { style: { display: 'grid', gap: '12px' } },
      tiles, total ? bar : null,
      h('div', { class: 'vtable-tools' }, h('label', { class: 'search' }, icon('search', 15), search), copy),
      tableHost, more);
  }

  registry.suggestions.add({
    id: 'compare', icon: 'compare', order: 10, title: 'Check a VCF against GEPER',
    text: 'Sign in, choose the patient and load the file. SOMA compares its variants with reviewed results.',
    run: () => actions.setUi({ panel: true }),
  });
  registry.commands.add({
    id: 'compare', usage: '[report-uuid]', description: 'Compare the loaded file with GEPER',
    run: (_, args) => run(args),
  });
}
