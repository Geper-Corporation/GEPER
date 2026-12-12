// GEPER feature: sign in with your own GEPER account, and choose the patient.

const STATE_TONE = { released: 'ok', approved: 'ok', under_review: 'warn', returned: 'warn', retracted: 'critical' };

export function setup(ctx) {
  const { registry, store, api, actions, h, icon, button, iconButton, ui } = ctx;
  const geper = () => store.get().status?.geper || {};
  const conversation = () => store.get().conversation;
  let pendingPatient = null;

  // ----- signing in and out -----
  function openLogin({ organisations } = {}) {
    const error = h('p', { class: 'form-error', role: 'alert', hidden: true });
    const email = h('input', { class: 'input', type: 'email', autocomplete: 'username', required: true, value: geper().account || '' });
    const password = h('input', { class: 'input', type: 'password', autocomplete: 'current-password', required: true });
    const code = h('input', { class: 'input mono', inputmode: 'numeric', autocomplete: 'one-time-code', maxlength: 8, required: true, placeholder: '6 digits' });
    const org = h('input', { class: 'input mono', placeholder: 'Only if you belong to several', autocomplete: 'off' });
    const orgField = organisations?.length
      ? h('label', { class: 'field' }, h('span', null, 'Organisation'),
        h('select', { class: 'select', ref: (el) => { el.addEventListener('change', () => { org.value = el.value; }); } },
          organisations.map((o) => h('option', { value: o.org_id }, o.name))))
      : h('details', { class: 'more' }, h('summary', null, icon('chevron-right', 14), 'Organisation id'),
        h('div', null, h('label', { class: 'field' }, h('span', null, 'Organisation id'), org)));
    if (organisations?.length) org.value = organisations[0].org_id;
    dialog = ui.dialog({
      title: 'Sign in to GEPER',
      description: `Your own GEPER account at ${geper().url || 'the configured server'}. GEPER’s roles, consent checks and audit log apply.`,
      initialFocus: geper().account ? password : email,
      body: [
        h('label', { class: 'field' }, h('span', null, 'Email'), email),
        h('label', { class: 'field' }, h('span', null, 'Password'), password),
        h('label', { class: 'field' }, h('span', null, 'Authenticator code'), code),
        orgField, error,
      ],
      actions: [
        { label: 'Cancel', variant: 'ghost' },
        { label: 'Sign in', variant: 'primary', submit: true, run: async () => {
          error.hidden = true;
          try {
            await api.post('/api/geper/login', {
              email: email.value.trim(), password: password.value, totp_code: code.value.trim(), org_id: org.value.trim() || null,
            });
          } catch (failure) {
            password.value = '';
            if (failure.code === 'organisation_choice_required') {
              dialog.close();
              openLogin({ organisations: failure.details.organisations });
              return false;
            }
            error.textContent = failure.message;
            error.hidden = false;
            return false;
          }
          password.value = '';
          await afterAccountChange();
          ui.toast('Signed in to GEPER.', { type: 'success' });
          return true;
        } },
      ],
    });
  }
  let dialog = null;

  async function afterAccountChange(currentId) {
    await actions.refreshStatus();
    await actions.refreshConversations();
    const id = currentId || conversation()?.id;
    const known = store.get().conversations.some((c) => c.id === id);
    await actions.openConversation(known ? id : store.get().conversations[0].id);
  }

  async function signOut() {
    const ok = await ui.confirmDialog({
      title: 'Sign out of GEPER?',
      message: 'Patients, files and comparisons in every conversation are cleared from SOMA’s memory.',
      confirmLabel: 'Sign out',
    });
    if (!ok) return;
    await actions.attempt(async () => {
      const result = await api.post('/api/geper/logout');
      await afterAccountChange(result.current);
      ui.toast('Signed out. Patient data was cleared from memory.', { type: 'success' });
    });
  }

  registry.errorActions.add({ id: 'geper_login_required', label: 'Sign in', run: () => openLogin() });
  registry.errorActions.add({ id: 'geper_session_expired', label: 'Sign in', run: () => openLogin() });
  registry.errorActions.add({
    id: 'other_patient', label: 'New conversation',
    run: async () => {
      const patient = pendingPatient;
      await actions.newConversation({ title: '' });
      await choosePatient(patient);
    },
  });
  registry.errorActions.add({
    id: 'duplicate_mrn', label: 'See the records',
    run: (_, error) => showDuplicates(error.details.matches || [], pendingPatient),
  });

  // Several GEPER records share one MRN: show them so a person can decide.
  function showDuplicates(matches, mrn) {
    const rows = matches.map((m) => h('li', null,
      h('div', { class: 'patient-identity' },
        h('strong', null, m.name || 'Name not available'),
        h('span', { class: 'small muted' }, [m.dob && `Born ${m.dob}`, m.sex].filter(Boolean).join(', ') || ' '),
        ui.idPill(m.patient_id, { size: 0 })),
      button('Use this patient', { size: 'sm', onClick: async () => { dupDialog.close(); await choosePatient(m.patient_id); } })));
    const dupDialog = ui.dialog({
      title: `MRN ${mrn} belongs to ${matches.length} records`,
      description: 'A medical record number should identify one patient. Ask a GEPER administrator to resolve the duplicate. '
        + 'Only choose a record here if you have confirmed it is the right patient.',
      size: 'wide',
      body: h('ul', { class: 'analysis-list duplicate-list' }, rows),
      actions: [{ label: 'Close', variant: 'ghost' }],
    });
  }

  // ----- top bar and sidebar -----
  registry.statusItems.add({
    id: 'geper', order: 20,
    render() {
      const status = geper();
      const reachable = store.get().health?.geper?.ok;
      const state = status.signed_in ? 'ok' : reachable === false ? 'error' : 'warn';
      const label = status.signed_in ? 'Signed in' : reachable === false ? 'Not reachable' : 'Not signed in';
      const chip = h('button', { type: 'button', class: 'chip', dataset: { state }, title: `GEPER at ${status.url || ''}` },
        h('span', { class: 'dot' }), h('span', { class: 'chip-label' }, 'GEPER'), label);
      chip.addEventListener('click', () => (status.signed_in
        ? ui.menu(chip, [{ label: 'Sign out of GEPER', icon: 'log-out', run: signOut }])
        : openLogin()));
      return chip;
    },
  });

  registry.accountItems.add({
    id: 'geper', order: 10,
    render() {
      const status = geper();
      if (!status.signed_in) {
        return button('Sign in to GEPER', { variant: '', iconName: 'log-in', class: 'btn btn-block', onClick: () => openLogin() });
      }
      const initials = (status.identity?.full_name || status.account || '?').split('@')[0].split(/[._-]/).map((p) => p[0]).join('').slice(0, 2).toUpperCase();
      return h('div', { class: 'account' },
        h('span', { class: 'account-avatar', 'aria-hidden': 'true' }, initials),
        h('span', { class: 'account-text' },
          h('strong', { title: status.account }, status.identity?.full_name || status.account),
          h('span', { title: status.identity ? `${status.identity.registration_number}, ${status.identity.hospital}` : '' },
            status.identity?.hospital || 'Signed in to GEPER')),
        iconButton('log-out', 'Sign out of GEPER', { onClick: signOut }));
    },
  });

  // ----- case sheet -----
  registry.panels.add({
    id: 'geper-sign-in', title: 'Sign in to GEPER', order: 10, step: true,
    state: () => (geper().signed_in ? 'done' : 'active'),
    hint: () => (geper().signed_in ? `Signed in as ${geper().account}` : 'Uses your own GEPER account.'),
    render: () => (geper().signed_in
      ? h('span', { hidden: true })
      : button('Sign in', { variant: 'primary', iconName: 'log-in', onClick: () => openLogin() })),
  });

  registry.panels.add({
    id: 'patient', title: 'Choose the patient', order: 20, step: true,
    state: () => (conversation()?.context?.patient ? 'done' : geper().signed_in ? 'active' : 'locked'),
    hint: () => (conversation()?.context?.patient ? null : 'Enter the hospital MRN, or the GEPER patient id (a UUID).'),
    render() {
      const patient = conversation()?.context?.patient;
      if (patient) return analysesView(patient, patient.analyses, true);
      if (!geper().signed_in) return h('p', { class: 'small muted', style: { margin: 0 } }, 'Sign in to GEPER first.');
      const input = h('input', { class: 'input mono', placeholder: 'MRN or patient UUID', 'aria-label': 'Patient MRN or GEPER id', dataset: { keep: 'patient-id' }, spellcheck: 'false', autocomplete: 'off' });
      const search = patientSearch();
      const load = button('Load', { variant: 'primary' });
      const submit = async () => {
        if (!input.value.trim()) { input.focus(); return; }
        ui.setBusy(load, true);
        await choosePatient(input.value.trim());
        ui.setBusy(load, false);
      };
      load.addEventListener('click', submit);
      input.addEventListener('keydown', (e) => { if (e.key === 'Enter') submit(); });
      return [h('div', { class: 'form-row' }, input, load), search];
    },
  });

  // Search GEPER by name. A name never identifies a patient, so the person chooses
  // from the list, with date of birth, sex and MRN shown to tell people apart.
  function patientSearch() {
    const query = h('input', { class: 'input', type: 'search', placeholder: 'Search by name', 'aria-label': 'Search patients by name', dataset: { keep: 'patient-search' }, autocomplete: 'off' });
    const results = h('div', { 'aria-live': 'polite' });
    let timer = null;
    let latest = 0;
    const run = async () => {
      const text = query.value.trim();
      const ticket = ++latest;
      if (text.length < 2) { ui.clear(results); return; }
      try {
        const { items, total } = await api.get(`/api/geper/patients?q=${encodeURIComponent(text)}`);
        if (ticket !== latest) return;  // a newer search is already running
        ui.clear(results);
        if (!items.length) {
          results.append(h('p', { class: 'small muted', style: { margin: 0 } }, 'GEPER found no patient with that name.'));
          return;
        }
        results.append(h('ul', { class: 'analysis-list patient-results' }, items.map((p) => h('li', null,
          h('div', { class: 'patient-identity' },
            h('strong', null, p.name || 'Name not available'),
            h('span', { class: 'small muted' }, [p.dob && `Born ${p.dob}`, p.sex, p.mrn && `MRN ${p.mrn}`, p.disabled && 'disabled']
              .filter(Boolean).join(', ') || ' ')),
          button('Choose', { size: 'sm', onClick: () => choosePatient(p.patient_id) })))));
        if (total > items.length) results.append(h('p', { class: 'tiny muted', style: { margin: 0 } }, `Showing ${items.length} of ${total}. Type more of the name to narrow it.`));
      } catch (error) {
        if (ticket !== latest) return;
        ui.clear(results);
        results.append(h('p', { class: 'form-error' }, error.message));
      }
    };
    query.addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(run, 300); });
    return h('div', { class: 'step-content' }, query, results);
  }

  async function choosePatient(patientId) {
    const current = conversation();
    if (!current) return;
    pendingPatient = patientId;
    await actions.attempt(async () => {
      actions.applyConversation(await api.post(`/api/conversations/${current.id}/patient`, { patient_id: patientId }));
    });
  }

  function stateBadge(state) {
    const label = state.replace(/_/g, ' ');
    return h('span', { class: `badge badge-${STATE_TONE[state] || 'neutral'}` }, label);
  }

  // Who the patient is, so the clinician can confirm the right record.
  function identityView(patient) {
    const facts = [patient.dob && `Born ${patient.dob}`, patient.sex].filter(Boolean).join(', ');
    return h('div', { class: 'patient-identity' },
      patient.mrn ? h('span', { class: 'mrn' }, h('span', { class: 'muted' }, 'MRN '), patient.mrn) : null,
      patient.name ? h('strong', null, patient.name) : null,
      facts ? h('span', { class: 'small muted' }, facts) : null,
      h('span', { class: 'small' }, ui.idPill(patient.id || patient.patient_id, { size: 0, label: 'GEPER id ' })));
  }

  const CONSENT_TONE = { active: 'ok', withdrawn: 'critical', superseded: 'neutral' };
  const ORDER_TONE = { placed: 'accent', cancelled: 'critical', reported: 'ok' };

  // Consents and orders exactly as GEPER lists them. "Not shown" (no permission) differs from "none".
  function recordsView(patient) {
    const section = (title, rows, empty, draw) => h('details', { class: 'more records', open: true },
      h('summary', null, icon('chevron-right', 14), title, rows ? ` (${rows.length})` : ''),
      h('div', null, rows === null || rows === undefined
        ? h('p', { class: 'small muted', style: { margin: 0 } }, 'Your GEPER role cannot read these.')
        : rows.length ? h('ul', { class: 'analysis-list' }, rows.map(draw)) : h('p', { class: 'small muted', style: { margin: 0 } }, empty)));
    return [
      section('Consents', patient.consents, 'GEPER has no consent record. No record is not consent.', (c) => h('li', null,
        h('span', { class: 'small', style: { flex: 1 } }, c.scope),
        h('span', { class: `badge badge-${CONSENT_TONE[c.status] || 'neutral'}`, title: 'The status of this record, not a decision that processing is allowed' }, c.status))),
      section('Orders', patient.orders, 'GEPER has no order for this patient.', (o) => h('li', null,
        h('span', { class: 'small', style: { flex: 1 }, title: `Test ${o.test_id}` }, 'Test ', h('span', { class: 'mono' }, ui.format.shortId(o.test_id)), o.priority ? h('span', { class: 'muted' }, ` ${o.priority}`) : null),
        h('span', { class: `badge badge-${ORDER_TONE[o.state] || 'neutral'}` }, String(o.state).replace(/_/g, ' ')))),
    ];
  }

  function analysesView(patient, analyses, compact) {
    const items = analyses.map((a) => h('li', { dataset: { reviewed: String(a.reviewed) } },
      ui.idPill(a.interpretation_id, { size: 8 }),
      a.reviewed && a.variant_count !== undefined ? h('span', { class: 'tiny muted num' }, ui.format.plural(a.variant_count, 'variant')) : null,
      a.report_states.length ? a.report_states.map(stateBadge) : h('span', { class: 'badge' }, 'no report'),
      a.reviewed ? null : h('span', { title: 'Not reviewed: its variants are withheld' }, icon('lock', 14))));
    return h('div', { class: 'step-content' },
      compact ? identityView(patient) : null,
      compact ? recordsView(patient) : null,
      analyses.length
        ? h('ul', { class: 'analysis-list' }, items)
        : h('p', { class: 'small muted', style: { margin: 0 } }, 'GEPER has no analyses for this patient yet.'));
  }

  registry.renderers.set('patient', (part) => {
    const data = part.data;
    const { patient_id: id, analyses } = data;
    const reviewed = analyses.filter((a) => a.reviewed).length;
    return h('div', { class: 'event-card' },
      h('div', { class: 'event-head' }, h('span', { class: 'event-icon' }, icon('helix', 16)),
        h('span', { class: 'event-title' }, h('strong', null, 'Patient selected'),
          h('span', { class: 'mono' }, data.mrn ? `MRN ${data.mrn}` : id)),
        h('span', { class: 'badge badge-accent' }, `${reviewed} of ${analyses.length} reviewed`)),
      h('div', { class: 'event-body' }, identityView(data), analysesView(data, analyses, false)));
  });

  // ----- commands -----
  registry.commands.add({ id: 'login', description: 'Sign in to GEPER', run: () => openLogin() });
  registry.commands.add({ id: 'logout', description: 'Sign out of GEPER and clear patient data', run: signOut });
  registry.commands.add({
    id: 'patient', usage: '<MRN or UUID>', description: 'Choose the patient for this conversation',
    run: async (_, args) => {
      if (!args) { actions.setUi({ panel: true }); return; }
      await choosePatient(args);
    },
  });
}
