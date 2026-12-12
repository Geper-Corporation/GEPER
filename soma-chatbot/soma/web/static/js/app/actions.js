// Actions shared by the shell and every feature. Features call these instead of
// talking to the store directly, so state stays consistent.
import { ApiError } from '../core/api.js';
import { toast } from '../core/ui.js';

export function createActions(ctx) {
  const { api, store, bus, registry } = ctx;

  function summary(conversation) {
    const { messages, context, ...rest } = conversation;
    return { ...rest, message_count: messages.length };
  }

  const actions = {
    async refreshStatus() {
      const status = await api.get('/api/status');
      store.set({ status });
      return status;
    },

    async refreshConversations() {
      const { conversations } = await api.get('/api/conversations');
      store.set({ conversations });
    },

    setConversation(conversation) {
      const conversations = store.get().conversations.filter((c) => c.id !== conversation.id);
      store.set({ conversation, conversations: [summary(conversation), ...conversations].sort((a, b) => b.updated - a.updated) });
      bus.emit('conversation:updated', conversation);
    },

    async openConversation(id) {
      const { conversation } = await api.get(`/api/conversations/${id}`);
      actions.setConversation(conversation);
      actions.setUi({ sidebar: false });
      return conversation;
    },

    async refreshConversation() {
      const current = store.get().conversation;
      if (current) return actions.openConversation(current.id);
      return null;
    },

    async newConversation({ title = '' } = {}) {
      const existing = store.get().conversation;
      if (existing && !existing.messages.length && !existing.context.patient && !existing.context.file && !title) {
        bus.emit('composer:focus');
        return existing;
      }
      const { conversation } = await api.post('/api/conversations', { title });
      actions.setConversation(conversation);
      actions.setUi({ sidebar: false });
      bus.emit('composer:focus');
      return conversation;
    },

    async renameConversation(id, title) {
      const { conversation } = await api.patch(`/api/conversations/${id}`, { title });
      if (store.get().conversation?.id === id) actions.setConversation(conversation);
      else await actions.refreshConversations();
    },

    async deleteConversation(id) {
      const result = await api.del(`/api/conversations/${id}`);
      store.set({ conversations: result.conversations });
      if (store.get().conversation?.id === id) await actions.openConversation(result.current);
    },

    // Applies a server answer of the form { conversation } to the screen.
    applyConversation(result) {
      if (result?.conversation) actions.setConversation(result.conversation);
      return result?.conversation;
    },

    current: () => store.get().conversation,

    setUi(patch) {
      store.set((s) => ({ ui: { ...s.ui, ...patch } }));
    },

    showError(error) {
      if (error?.name === 'AbortError') return;
      const message = error instanceof ApiError || error instanceof Error ? error.message : String(error);
      const handler = error?.code ? registry.errorActions.get(error.code) : null;
      toast(message, {
        type: 'error',
        action: handler ? { label: handler.label, run: () => handler.run(ctx, error) } : undefined,
      });
    },

    // Runs `work`, showing any failure as a toast. Returns undefined on failure.
    async attempt(work) {
      try {
        return await work();
      } catch (error) {
        actions.showError(error);
        return undefined;
      }
    },

    async runCommand(text) {
      const [name, ...rest] = text.trim().slice(1).split(/\s+/);
      const command = registry.commands.get(name.toLowerCase());
      if (!command) {
        toast(`There is no /${name} command. Type / to see the list.`, { type: 'warn' });
        return false;
      }
      await actions.attempt(() => command.run(ctx, rest.join(' ').trim()));
      return true;
    },

    async reloadAfterReset() {
      const boot = await api.get('/api/bootstrap');
      store.set({ status: boot.status, conversations: boot.conversations });
      await actions.openConversation(boot.current);
      toast('Your SOMA session had expired, so its conversations were cleared from memory.', { type: 'warn', timeout: 8000 });
    },
  };
  return actions;
}
