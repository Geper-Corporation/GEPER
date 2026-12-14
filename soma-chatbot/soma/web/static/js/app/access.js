// Fits Soma to the signed-in staff member (soma/roles.py): their greeting, their
// starter questions, and no case steps their GEPER roles do not allow. This is a
// convenience only: GEPER, and Soma's own routes, still refuse what the roles
// do not include. Outside hospital mode `access` is null and nothing changes.

// Soma feature -> the registered items that belong to it.
const FEATURE_ITEMS = {
  geper: { panels: ['patient'], commands: ['patient'] },
  compare: { panels: ['file', 'compare'], suggestions: ['compare'], commands: ['compare', 'upload'], dropHandlers: ['vcf'], composerActions: ['attach'] },
  reports: { panels: ['report'], commands: ['report'] },
};

export function hiddenItems(access) {
  const hidden = { panels: new Set(), suggestions: new Set(), commands: new Set(), dropHandlers: new Set(), composerActions: new Set() };
  for (const feature of access?.features?.hidden || []) {
    for (const [slot, ids] of Object.entries(FEATURE_ITEMS[feature] || {})) ids.forEach((id) => hidden[slot].add(id));
  }
  return hidden;
}

export function applyAccess(ctx, access) {
  if (!access) return;
  const { registry, bus, h } = ctx;
  const hidden = hiddenItems(access);
  for (const [slot, ids] of Object.entries(hidden)) ids.forEach((id) => registry[slot].remove(id));

  (access.starters || []).forEach((item, index) => {
    if (item.feature) return;  // stands for a feature's own card, which stays if allowed
    registry.suggestions.add({
      id: item.id, icon: item.icon || 'message', order: 20 + index, title: item.title, text: item.text,
      run: () => bus.emit('composer:fill', item.prompt),
    });
  });

  if (hidden.panels.has('compare')) {
    registry.panels.add({
      id: 'role-note', order: 90,
      render: () => h('p', { class: 'small muted', style: { margin: 0 } },
        'Checking a VCF against a patient’s reviewed report needs the Interpreter or Approver role. '
        + 'You can still ask Soma questions about your own work.'),
    });
  }
}
