// Which parts of the console a signed-in person sees.
// Capabilities from GET /auth/me/roles are a menu hint only: the server checks
// every action again, so hiding a section is about clarity, never security.

export const SECTIONS = Object.freeze([
  { id: "worklist", label: "Worklist", any: ["report.list", "order.read", "sample.read", "report.corrected_notice.read"] },
  { id: "patients", label: "Patients", any: ["patient.read"] },
  { id: "orders", label: "Orders", any: ["order.read"] },
  { id: "lab", label: "Lab", any: ["sample.read"] },
  { id: "reports", label: "Reports", any: ["report.list", "report.read"] },
  { id: "corrected", label: "Corrected reports", any: ["report.corrected_notice.read"] },
  { id: "exceptions", label: "Exceptions", roles: ["administrator", "orderer", "lab_technician", "interpreter", "approver", "auditor"] },
  { id: "knowledge", label: "Knowledge", any: ["knowledge.search", "knowledge.list"] },
  { id: "soma", label: "Soma assistant", any: ["knowledge.search"], href: "/soma", external: true },
  { id: "retractions", label: "Retractions", any: ["report.approve"], roles: ["auditor", "administrator"] },
  { id: "documents", label: "Procedure documents", any: ["knowledge.upload", "knowledge.approve", "knowledge.retire"] },
  { id: "admin", label: "Administration", roles: ["administrator"] },
  { id: "audit", label: "Audit and compliance", roles: ["auditor", "legal_and_privacy", "administrator"] },
  { id: "support", label: "GEPER Labs support", roles: ["administrator"] },
]);

function norm(s) {
  return String(s || "").trim().toLowerCase().replace(/[\s-]+/g, "_");
}

export function capabilitySet(me) {
  const caps = me && Array.isArray(me.capabilities) ? me.capabilities : [];
  return new Set(caps.map(String));
}

export function roleSet(me) {
  const roles = me && Array.isArray(me.roles) ? me.roles : [];
  return new Set(roles.map(norm));
}

export function can(me, capability) {
  return capabilitySet(me).has(capability);
}

export function visibleSections(me) {
  const caps = capabilitySet(me);
  const roles = roleSet(me);
  return SECTIONS.filter((s) => {
    if (s.any && s.any.some((c) => caps.has(c))) return true;
    if (s.roles && s.roles.some((r) => roles.has(r))) return true;
    return false;
  });
}

export function roleLabel(role) {
  const r = norm(role);
  const names = {
    orderer: "Orderer", lab_technician: "Lab technician", interpreter: "Interpreter", approver: "Approver",
    administrator: "Administrator", auditor: "Auditor", legal_and_privacy: "Legal and privacy", system: "System",
  };
  return names[r] || String(role || "");
}
