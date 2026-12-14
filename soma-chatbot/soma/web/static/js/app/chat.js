// The conversation thread and the message box. Each message part is drawn by
// the renderer registered for its type, so features add new kinds of content
// (comparison results, file cards, ...) without changing this file.
import { button, clear, h, icon, iconButton } from '../core/dom.js';
import { renderMarkdown } from '../core/markdown.js';
import { copyText, format, toast } from '../core/ui.js';
import { brandMark } from './shell.js';

export function registerCoreRenderers(ctx) {
  ctx.registry.renderers.set('text', (part) => renderMarkdown(part.text, { copy: copyText }));
  ctx.registry.renderers.set('notice', (part) => h('div', { class: 'notice', dataset: { level: part.level || 'info' } },
    icon(part.level === 'error' ? 'alert' : 'info', 16), h('p', null, part.text)));
}

export function mountChat(ctx, host) {
  const { store, registry, actions, bus, api } = ctx;
  const inner = h('div', { class: 'thread-inner' });
  const thread = h('section', { class: 'thread', 'aria-label': 'Conversation', tabindex: '-1' }, inner);
  const jump = button('Latest', { iconName: 'arrow-down', size: 'sm', class: 'btn btn-sm jump-latest', hidden: true,
    onClick: () => scrollToEnd(true) });
  const live = h('div', { class: 'sr-only', 'aria-live': 'polite' });
  const composer = buildComposer();
  host.append(thread, jump, live, composer.wrap);

  let stick = true;
  let turn = null;   // the answer being written: { el, body, status, text, controller }

  thread.addEventListener('scroll', () => {
    stick = thread.scrollHeight - thread.scrollTop - thread.clientHeight < 80;
    jump.hidden = stick;
  });
  function scrollToEnd(smooth = false) {
    thread.scrollTo({ top: thread.scrollHeight, behavior: smooth ? 'smooth' : 'auto' });
    stick = true;
    jump.hidden = true;
  }

  // ----- drawing -----
  function draw() {
    const conversation = store.get().conversation;
    clear(inner);
    if (!conversation) return;
    if (!conversation.messages.length && !turn) inner.append(welcome());
    conversation.messages.forEach((message, index) => {
      inner.append(drawMessage(message, conversation.messages[index - 1]));
    });
    if (turn && turn.conversationId === conversation.id) {
      if (turn.userEl) inner.append(turn.userEl);
      inner.append(turn.el);
    }
    if (stick) requestAnimationFrame(() => scrollToEnd());
  }

  function drawParts(message) {
    return message.parts.map((part) => {
      const renderer = registry.renderers.get(part.type);
      if (!renderer) return h('p', { class: 'render-failed' }, `This content (${part.type}) needs a feature that is not enabled.`);
      try {
        return renderer(part, ctx, message);
      } catch (error) {
        console.error(error);
        return h('p', { class: 'render-failed' }, 'This part could not be shown.');
      }
    });
  }

  function drawMessage(message, previous) {
    if (message.role === 'user') {
      const text = message.parts.map((p) => p.text || '').join('\n');
      return h('article', { class: 'msg msg-user' },
        h('div', { class: 'bubble' }, text),
        h('div', { class: 'msg-foot' },
          iconButton('copy', 'Copy message', { size: 'sm', onClick: () => copyText(text) }),
          h('span', { class: 'msg-time', title: format.dateTime(message.time) }, format.time(message.time))));
    }
    if (message.role === 'event') {
      return h('article', { class: 'msg msg-event', dataset: { anchor: message.id } }, h('div', { class: 'msg-body' }, drawParts(message)));
    }
    const text = message.parts.filter((p) => p.type === 'text').map((p) => p.text).join('\n\n');
    const foot = h('div', { class: 'msg-foot' },
      text ? iconButton('copy', 'Copy answer', { size: 'sm', onClick: () => copyText(text) }) : null,
      message.status === 'error' && previous?.role === 'user'
        ? button('Try again', { size: 'sm', variant: 'ghost', iconName: 'retry',
          onClick: () => send(previous.parts.map((p) => p.text || '').join('\n'), message.id) })
        : null,
      message.status === 'stopped' ? h('span', { class: 'stopped-note' }, 'Stopped') : null,
      h('span', { class: 'msg-time', title: format.dateTime(message.time) }, format.time(message.time)));
    return h('article', { class: 'msg msg-assistant' },
      brandMark('msg-avatar'), h('div', { class: 'msg-body' }, drawParts(message), foot));
  }

  function welcome() {
    // Staff sign-in mode: fitted to the person's GEPER roles (soma/roles.py, app/access.js).
    const access = store.get().access;
    const roles = access?.roles || [];
    const greeting = access?.greeting || {
      title: 'Start a case, or ask a question',
      text: 'Load a VCF to check it against GEPER’s reviewed results, or ask about genes, variants, ClinVar and the GEPER code. Answers come from a model running on this computer.',
    };
    const cards = registry.suggestions.list().map((item) => h('button', {
      type: 'button', class: 'suggestion', onClick: () => actions.attempt(() => item.run(ctx)),
    }, icon(item.icon || 'message', 18), h('strong', null, item.title), h('span', null, item.text)));
    return h('div', { class: 'welcome' },
      h('div', { class: 'welcome-mark' }, h('img', { src: '/static/img/soma-mark.webp', alt: '' })),
      h('div', null,
        h('h1', null, greeting.title),
        h('p', null, greeting.text),
        roles.length ? h('p', { class: 'welcome-roles' }, roles.map((r) => h('span', { class: 'role-chip' }, r))) : null),
      cards.length ? h('div', { class: 'suggestions' }, cards) : null);
  }

  // ----- sending -----
  async function send(text, retryOf) {
    const conversation = store.get().conversation;
    text = text.trim();
    if (!text || !conversation) return;
    if (store.get().busy) { toast('SOMA is still answering. Wait, or press Stop.', { type: 'warn' }); return; }
    if (text.startsWith('/')) {
      composer.clear();
      await actions.runCommand(text);
      return;
    }
    const statusText = h('span', null, 'Thinking');
    const body = h('div', { class: 'msg-body' },
      h('div', { class: 'msg-status' }, h('span', { class: 'typing', 'aria-hidden': 'true' }, h('i'), h('i'), h('i')), statusText));
    turn = {
      conversationId: conversation.id, text: '', frame: 0, controller: new AbortController(),
      userEl: retryOf ? null : h('article', { class: 'msg msg-user' }, h('div', { class: 'bubble' }, text)),
      el: h('article', { class: 'msg msg-assistant', 'aria-busy': 'true' }, brandMark('msg-avatar'), body),
      body, statusText,
    };
    if (retryOf) {
      // The failed answer is replaced; hide it now.
      store.set({ conversation: { ...conversation, messages: conversation.messages.filter((m) => m.id !== retryOf) } });
    }
    // On a slow computer the first words can take minutes; show that it is still working.
    const started = Date.now();
    let label = 'Thinking';
    turn.setStatus = (text) => { label = text; tick(); };
    const tick = () => {
      const seconds = Math.round((Date.now() - started) / 1000);
      statusText.textContent = seconds >= 5 ? `${label} (${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')})` : label;
    };
    const timer = setInterval(tick, 1000);
    turn.stopTimer = () => clearInterval(timer);
    composer.clear();
    store.set({ busy: true });
    stick = true;
    draw();
    live.textContent = 'SOMA is answering.';
    const current = turn;
    try {
      await api.stream(`/api/conversations/${conversation.id}/messages`, { text, retry_of: retryOf || '' },
        (event) => onEvent(current, event), { signal: current.controller.signal });
    } catch (error) {
      if (error.name !== 'AbortError') actions.showError(error);
    } finally {
      current.stopTimer();
      turn = null;
      store.set({ busy: false });
      await actions.attempt(async () => {
        if (store.get().conversation?.id === current.conversationId) await actions.refreshConversation();
        else await actions.refreshConversations();
      });
      draw();
      live.textContent = 'Answer finished.';
      bus.emit('composer:focus');
    }
  }

  function onEvent(current, event) {
    if (event.type === 'status') {
      current.setStatus(event.text);
    } else if (event.type === 'delta' || event.type === 'reset') {
      current.text = event.type === 'reset' ? '' : current.text + event.text;
      if (!current.frame) {
        current.frame = requestAnimationFrame(() => {
          current.frame = 0;
          const status = current.body.querySelector('.msg-status');
          clear(current.body).append(renderMarkdown(current.text, { copy: copyText }));
          if (!current.text && status) current.body.append(status);
          if (stick) scrollToEnd();
        });
      }
    } else if (event.type === 'error') {
      actions.showError(Object.assign(new Error(event.message), { code: event.code }));
    }
    bus.emit('chat:event', event);
  }

  async function stop() {
    if (!turn) return;
    const current = turn;
    current.setStatus('Stopping');
    await actions.attempt(() => api.post(`/api/conversations/${current.conversationId}/stop`));
    // If the server cannot be reached, give up waiting after a moment.
    setTimeout(() => { if (turn === current) current.controller.abort(); }, 8000);
  }

  // ----- message box -----
  function buildComposer() {
    const textarea = h('textarea', {
      rows: 1, placeholder: 'Ask SOMA, or type / for commands', 'aria-label': 'Message SOMA', maxlength: 8000,
    });
    const actionsHost = h('div', { class: 'composer-context' });
    const contextHost = h('div', { class: 'composer-context' });
    const sendButton = h('button', { type: 'button', class: 'btn btn-primary send-btn', 'aria-label': 'Send', title: 'Send (Enter)' }, icon('send', 18));
    const palette = h('div', { class: 'palette', role: 'listbox', hidden: true });
    const box = h('div', { class: 'composer' }, palette, textarea,
      h('div', { class: 'composer-bar' }, actionsHost, contextHost, h('span', { class: 'spacer' }), sendButton));
    const wrap = h('div', { class: 'composer-wrap' }, box,
      h('p', { class: 'composer-hint' }, 'SOMA can be wrong. Confirm results against the signed GEPER report.'));
    let choices = [];
    let selected = 0;

    const resize = () => {
      textarea.style.height = 'auto';
      textarea.style.height = `${Math.min(textarea.scrollHeight, window.innerHeight * 0.4)}px`;
    };
    function updatePalette() {
      const value = textarea.value;
      if (!value.startsWith('/') || value.includes('\n') || /^\/\S+\s/.test(value)) { palette.hidden = true; choices = []; return; }
      const query = value.slice(1).toLowerCase();
      choices = registry.commands.list().filter((c) => c.id.startsWith(query));
      selected = Math.min(selected, Math.max(choices.length - 1, 0));
      clear(palette);
      palette.hidden = !choices.length;
      choices.forEach((command, index) => palette.append(h('button', {
        type: 'button', role: 'option', 'aria-selected': String(index === selected),
        onMousedown: (e) => { e.preventDefault(); choose(index); },
      }, h('code', null, `/${command.id}`), h('span', null, command.description),
      command.usage ? h('span', { class: 'mono tiny' }, command.usage) : null)));
    }
    function choose(index) {
      const command = choices[index];
      if (!command) return;
      textarea.value = `/${command.id}${command.usage ? ' ' : ''}`;
      palette.hidden = true;
      if (!command.usage) send(textarea.value);
      textarea.focus();
    }
    function drawActions() {
      clear(actionsHost);
      for (const item of registry.composerActions.list()) {
        actionsHost.append(iconButton(item.icon, item.label, { onClick: () => actions.attempt(() => item.run(ctx)) }));
      }
    }
    function drawContext() {
      const context = store.get().conversation?.context;
      clear(contextHost);
      if (context?.patient) contextHost.append(h('span', { class: 'badge badge-accent', title: context.patient.id }, icon('helix', 12),
        context.patient.mrn ? `MRN ${context.patient.mrn}` : format.shortId(context.patient.id)));
      if (context?.file) contextHost.append(h('span', { class: 'badge', title: context.file.name }, icon('file', 12), context.file.name));
    }
    function drawSend() {
      const busy = store.get().busy;
      clear(sendButton).append(icon(busy ? 'stop' : 'send', 18));
      sendButton.setAttribute('aria-label', busy ? 'Stop answering' : 'Send');
      sendButton.title = busy ? 'Stop answering' : 'Send (Enter)';
    }

    textarea.addEventListener('input', () => { resize(); updatePalette(); });
    textarea.addEventListener('keydown', (event) => {
      if (!palette.hidden && choices.length) {
        if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
          event.preventDefault();
          selected = (selected + (event.key === 'ArrowDown' ? 1 : -1) + choices.length) % choices.length;
          updatePalette();
          return;
        }
        if (event.key === 'Tab' || (event.key === 'Enter' && !event.shiftKey && textarea.value.trim().length <= 1 + choices[selected].id.length)) {
          event.preventDefault();
          choose(selected);
          return;
        }
        if (event.key === 'Escape') { palette.hidden = true; return; }
      }
      if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        if (!store.get().busy) send(textarea.value);
      } else if (event.key === 'Escape' && store.get().busy) {
        stop();
      }
    });
    textarea.addEventListener('blur', () => setTimeout(() => { palette.hidden = true; }, 120));
    sendButton.addEventListener('click', () => (store.get().busy ? stop() : send(textarea.value)));
    registry.composerActions.onChange(drawActions);
    store.watch((s) => s.busy, drawSend);
    store.watch((s) => s.conversation?.context, drawContext);
    bus.on('composer:focus', () => textarea.focus());
    bus.on('composer:fill', (text) => { textarea.value = text; resize(); textarea.focus(); });
    // Sends text as if typed, for example what the microphone heard.
    bus.on('composer:send', (text) => { if (!store.get().busy && text?.trim()) send(text); });
    drawActions();
    drawSend();
    drawContext();
    return { wrap, clear: () => { textarea.value = ''; resize(); palette.hidden = true; } };
  }

  // ----- files dropped on the thread -----
  let overlay = null;
  let depth = 0;
  const hasFiles = (e) => [...(e.dataTransfer?.types || [])].includes('Files');
  host.parentElement.addEventListener('dragenter', (e) => {
    if (!hasFiles(e) || !registry.dropHandlers.list().length) return;
    depth += 1;
    if (!overlay) {
      overlay = h('div', { class: 'drop-overlay' }, icon('upload', 28), 'Drop the file to load it into this conversation');
      host.parentElement.append(overlay);
    }
  });
  host.parentElement.addEventListener('dragover', (e) => { if (hasFiles(e)) e.preventDefault(); });
  host.parentElement.addEventListener('dragleave', () => {
    depth = Math.max(0, depth - 1);
    if (!depth && overlay) { overlay.remove(); overlay = null; }
  });
  host.parentElement.addEventListener('drop', (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    depth = 0;
    overlay?.remove();
    overlay = null;
    const file = e.dataTransfer.files[0];
    const handler = registry.dropHandlers.list().find((d) => d.accepts(file));
    if (handler) actions.attempt(() => handler.handle(ctx, file));
    else toast(`SOMA cannot open ${file.name}. Drop a .vcf or .vcf.gz file.`, { type: 'warn' });
  });

  store.watch((s) => [s.conversation], () => {
    if (turn && store.get().conversation?.id !== turn.conversationId) stick = true;
    draw();
  });
  registry.suggestions.onChange(draw);
  bus.on('thread:scroll-to', (id) => {
    const target = inner.querySelector(`[data-anchor="${CSS.escape(id)}"]`);
    target?.scrollIntoView({ behavior: 'smooth', block: 'start' });
  });
  draw();
  return { send };
}
