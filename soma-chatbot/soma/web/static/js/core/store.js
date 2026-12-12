// A small observable state store and an event bus.

export function createStore(initial) {
  let state = initial;
  const listeners = new Set();
  const store = {
    get: () => state,
    set(patch) {
      const next = typeof patch === 'function' ? patch(state) : patch;
      state = { ...state, ...next };
      for (const listener of [...listeners]) {
        try { listener(state); } catch (error) { console.error(error); }
      }
    },
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    // Calls `listener(value)` only when `select(state)` changes (shallow for arrays).
    watch(select, listener) {
      let previous = select(state);
      return store.subscribe((s) => {
        const value = select(s);
        if (!same(value, previous)) {
          previous = value;
          listener(value);
        }
      });
    },
  };
  return store;
}

function same(a, b) {
  if (Array.isArray(a) && Array.isArray(b)) return a.length === b.length && a.every((v, i) => v === b[i]);
  return a === b;
}

export function createBus() {
  const handlers = new Map();
  return {
    on(type, handler) {
      if (!handlers.has(type)) handlers.set(type, new Set());
      handlers.get(type).add(handler);
      return () => handlers.get(type).delete(handler);
    },
    emit(type, detail) {
      for (const handler of [...(handlers.get(type) || [])]) {
        try { handler(detail); } catch (error) { console.error(error); }
      }
    },
  };
}
