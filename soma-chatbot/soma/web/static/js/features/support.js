// GEPER support: the draft ticket Soma makes for an Administrator, with its two buttons.
// Soma's model only makes the draft. Raise ticket sends it from the Administrator's own
// GEPER account, after one confirmation; Discard drops it. The server takes patient
// data out again before sending.

const CATEGORIES = {
  sign_in_or_access: 'Sign-in or access', reports: 'Reports', lab_or_samples: 'Lab or samples',
  analysis: 'Analysis', integration: 'Integration', performance: 'Performance', other: 'Other',
};
const PRIORITIES = { low: 'Low', normal: 'Normal', high: 'High', urgent: 'Urgent' };
const CLOSED = {
  raised: (d) => `Raised as ${d.reference}. GEPER support has been emailed.`,
  discarded: () => 'Discarded. Nothing was sent.',
  replaced: () => 'Replaced by a newer draft. Nothing was sent.',
};

export function setup(ctx) {
  const { registry, store, api, actions, h, icon, button, ui } = ctx;
  const conversation = () => store.get().conversation;

  function options(choices, chosen) {
    return Object.entries(choices).map(([value, label]) => h('option', { value, selected: value === chosen }, label));
  }

  async function post(draft, verb, body) {
    const current = conversation();
    if (!current) return;
    const result = await api.post(`/api/conversations/${current.id}/support-drafts/${draft.draft_id}/${verb}`, body);
    actions.applyConversation(result);
  }

  function confirmRaise(draft, fields) {
    const body = {
      subject: fields.subject.value, category: fields.category.value,
      priority: fields.priority.value, description: fields.description.value,
    };
    ui.dialog({
      title: 'Raise this ticket with GEPER support?',
      description: 'It is sent from your own GEPER account. GEPER support and you are emailed the ticket number. '
        + 'Anything that looks like patient data is taken out first.',
      body: h('p', { class: 'small' }, h('strong', null, body.subject)),
      actions: [
        { label: 'Cancel', variant: 'ghost' },
        { label: 'Raise ticket', icon: 'send', variant: 'primary', run: () => actions.attempt(() => post(draft, 'raise', body)) },
      ],
    });
  }

  registry.renderers.set('support_ticket_draft', (part) => {
    const draft = part.data;
    const open = draft.status === 'waiting';
    const fields = {
      subject: h('input', { class: 'input', value: draft.subject, maxlength: 200, disabled: !open, 'aria-label': 'Subject' }),
      category: h('select', { class: 'select', disabled: !open, 'aria-label': 'Category' }, options(CATEGORIES, draft.category)),
      priority: h('select', { class: 'select', disabled: !open, 'aria-label': 'Priority' }, options(PRIORITIES, draft.priority)),
      description: h('textarea', { class: 'textarea', rows: 8, maxlength: 10000, disabled: !open, 'aria-label': 'Description' }),
    };
    fields.description.value = draft.description;
    const head = h('div', { class: 'cmp-head' },
      h('span', { class: 'event-icon' }, icon(open ? 'message' : 'check', 16)),
      h('div', null,
        h('h3', null, open ? 'Draft support ticket' : 'Support ticket'),
        h('p', null, open ? draft.notice : (CLOSED[draft.status] || (() => ''))(draft))));
    const removed = draft.removed
      ? h('div', { class: 'notice', dataset: { level: 'warning' } }, icon('shield', 16),
        h('span', null, `${draft.removed} piece(s) that looked like patient data were taken out.`))
      : null;
    return h('div', { class: 'cmp' }, head,
      h('div', { class: 'cmp-analysis' },
        h('label', { class: 'field' }, h('span', null, 'Subject'), fields.subject),
        h('div', { class: 'form-row' },
          h('label', { class: 'field', style: { flex: 1 } }, h('span', null, 'Category'), fields.category),
          h('label', { class: 'field', style: { flex: 1 } }, h('span', null, 'Priority'), fields.priority)),
        h('label', { class: 'field' }, h('span', null, 'Description'), fields.description,
          h('small', null, draft.warning)),
        removed,
        open ? h('div', { class: 'form-row' },
          button('Raise ticket', { variant: 'primary', iconName: 'send', onClick: () => confirmRaise(draft, fields) }),
          button('Discard', { variant: 'ghost', iconName: 'x', onClick: () => actions.attempt(() => post(draft, 'discard')) }))
          : null));
  });
}
