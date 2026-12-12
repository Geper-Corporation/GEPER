// Extension points. Features add items here; the shell draws whatever is registered.
// See docs/WEB_ARCHITECTURE.md for the shape of each item.

class Slot {
  constructor(name) {
    this.name = name;
    this.items = [];
    this.listeners = new Set();
  }

  add(item) {
    if (!item || !item.id) throw new Error(`Every ${this.name} item needs an id.`);
    this.items = this.items.filter((i) => i.id !== item.id).concat(item)
      .sort((a, b) => (a.order ?? 100) - (b.order ?? 100));
    this.listeners.forEach((fn) => fn());
    return () => this.remove(item.id);
  }

  remove(id) {
    this.items = this.items.filter((i) => i.id !== id);
    this.listeners.forEach((fn) => fn());
  }

  get(id) {
    return this.items.find((i) => i.id === id);
  }

  list() {
    return this.items;
  }

  onChange(listener) {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }
}

export const SLOTS = [
  'panels',          // case-sheet sections: { id, title, order, step, state(ctx), hint(ctx), render(ctx) }
  'statusItems',     // top-bar chips: { id, order, render(ctx) }
  'banners',         // notices above the thread: { id, order, render(ctx) -> Node | null }
  'composerActions', // buttons beside the message box: { id, icon, label, order, run(ctx) }
  'suggestions',     // first-screen cards: { id, icon, title, text, order, run(ctx) }
  'commands',        // slash commands: { id: 'name', usage, description, run(ctx, args) }
  'settings',        // settings sections: { id, title, order, render(ctx) }
  'accountItems',    // sidebar footer: { id, order, render(ctx) }
  'dropHandlers',    // files dropped on the thread: { id, accepts(file), handle(ctx, file) }
  'errorActions',    // error code -> toast button: { id: code, label, run(ctx) }
];

export function createRegistry() {
  const registry = { renderers: new Map() };
  for (const name of SLOTS) registry[name] = new Slot(name);
  return registry;
}
