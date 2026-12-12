// Voice feature: ask SOMA by speaking, and hear answers in SOMA's voice.
// The recording is turned into a 16 kHz mono WAV here and sent only to SOMA's
// own server, which passes it to the speech-to-text service on the hospital's
// servers. Nothing is kept: not the recording, not the audio of the answer.

const MAX_SECONDS = 120;
const SAMPLE_RATE = 16000;
const PREFS = 'soma.voice';

function prefs() {
  try { return { readAloud: false, language: 'auto', ...JSON.parse(localStorage.getItem(PREFS) || '{}') }; } catch { return { readAloud: false, language: 'auto' }; }
}
function savePrefs(patch) {
  localStorage.setItem(PREFS, JSON.stringify({ ...prefs(), ...patch }));
}

// ----- WAV -----
function encodeWav(samples, rate) {
  const buffer = new ArrayBuffer(44 + samples.length * 2);
  const view = new DataView(buffer);
  const text = (offset, value) => [...value].forEach((ch, i) => view.setUint8(offset + i, ch.charCodeAt(0)));
  text(0, 'RIFF'); view.setUint32(4, 36 + samples.length * 2, true); text(8, 'WAVE');
  text(12, 'fmt '); view.setUint32(16, 16, true); view.setUint16(20, 1, true); view.setUint16(22, 1, true);
  view.setUint32(24, rate, true); view.setUint32(28, rate * 2, true); view.setUint16(32, 2, true); view.setUint16(34, 16, true);
  text(36, 'data'); view.setUint32(40, samples.length * 2, true);
  for (let i = 0; i < samples.length; i += 1) {
    const s = Math.max(-1, Math.min(1, samples[i]));
    view.setInt16(44 + i * 2, s < 0 ? s * 0x8000 : s * 0x7fff, true);
  }
  return new Blob([buffer], { type: 'audio/wav' });
}

async function toWav(recorded) {
  const decoder = new AudioContext();
  try {
    const decoded = await decoder.decodeAudioData(await recorded.arrayBuffer());
    const frames = Math.ceil(decoded.duration * SAMPLE_RATE);
    const offline = new OfflineAudioContext(1, Math.max(frames, 1), SAMPLE_RATE);
    const source = offline.createBufferSource();
    source.buffer = decoded;
    source.connect(offline.destination);
    source.start();
    const rendered = await offline.startRendering();
    return encodeWav(rendered.getChannelData(0), SAMPLE_RATE);
  } finally {
    decoder.close();
  }
}

export function setup(ctx) {
  const { registry, store, api, bus, h, icon, ui } = ctx;
  let status = { listen: { ok: false }, speak: { ok: false } };
  let recorder = null;
  let stopTimer = 0;
  let playing = null;
  let askedByVoice = false;
  const pill = h('div', { class: 'voice-pill', role: 'status', hidden: true });
  document.body.append(pill);

  function showPill(text) {
    pill.replaceChildren(icon('mic', 16), h('span', null, text));
    pill.hidden = !text;
  }

  function stopPlaying() {
    if (playing) {
      playing.audio.pause();
      URL.revokeObjectURL(playing.url);
      playing = null;
    }
  }

  async function speak(text) {
    stopPlaying();
    const language = prefs().language === 'auto' ? '' : prefs().language;
    const response = await fetch('/api/voice/speak', {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-SOMA': '1', Accept: 'audio/wav' },
      body: JSON.stringify({ text, language }),
    });
    if (!response.ok) {
      let detail = "SOMA's voice could not read this answer.";
      try { detail = (await response.json()).detail || detail; } catch { /* not JSON */ }
      ui.toast(detail, { type: 'warn' });
      return;
    }
    const url = URL.createObjectURL(await response.blob());
    const audio = new Audio(url);
    playing = { audio, url };
    audio.addEventListener('ended', () => { if (playing?.audio === audio) stopPlaying(); });
    await audio.play();
  }

  async function finishRecording(chunks, type) {
    showPill('Working out what you said');
    try {
      const wav = await toWav(new Blob(chunks, { type }));
      const language = prefs().language === 'auto' ? '' : prefs().language;
      const response = await fetch(`/api/voice/listen${language ? `?language=${language}` : ''}`, {
        method: 'POST', credentials: 'same-origin', body: wav,
        headers: { 'Content-Type': 'audio/wav', 'X-SOMA': '1', Accept: 'application/json' },
      });
      const body = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(body.detail || 'Speech-to-text did not answer.');
      if (!body.text) { ui.toast('SOMA did not hear any words. Try again, a little closer to the microphone.', { type: 'warn' }); return; }
      askedByVoice = true;
      bus.emit('composer:send', body.text);
    } catch (error) {
      ui.toast(error.message, { type: 'warn' });
    } finally {
      showPill('');
    }
  }

  async function toggleRecording() {
    if (recorder) { recorder.stop(); return; }
    if (store.get().busy) { ui.toast('Wait for SOMA to finish answering, or press Stop.', { type: 'warn' }); return; }
    stopPlaying();
    let stream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } });
    } catch {
      ui.toast('SOMA cannot use the microphone. Allow it for this page in the browser, then try again.', { type: 'warn' });
      return;
    }
    const chunks = [];
    recorder = new MediaRecorder(stream);
    recorder.addEventListener('dataavailable', (e) => { if (e.data.size) chunks.push(e.data); });
    recorder.addEventListener('stop', () => {
      clearTimeout(stopTimer);
      stream.getTracks().forEach((t) => t.stop());
      const type = recorder.mimeType;
      recorder = null;
      finishRecording(chunks, type);
    });
    recorder.start();
    stopTimer = setTimeout(() => recorder?.stop(), MAX_SECONDS * 1000);
    showPill('Listening. Press the microphone again when you have finished.');
  }

  // An answer arrives: read it aloud when asked by voice, or when the setting is on.
  bus.on('chat:event', (event) => {
    if (event.type !== 'message' || !status.speak.ok) return;
    const byVoice = askedByVoice;
    askedByVoice = false;
    if (!byVoice && !prefs().readAloud) return;
    const message = event.message || {};
    if (message.role !== 'assistant' || message.status === 'error') return;
    const text = (message.parts || []).filter((p) => p.type === 'text').map((p) => p.text).join('\n');
    if (text.trim()) speak(text).catch(() => {});
  });

  registry.commands.add({ id: 'quiet', description: 'Stop reading the answer aloud', run: () => stopPlaying() });

  registry.settings.add({
    id: 'voice', title: 'Voice', order: 30,
    render() {
      const current = prefs();
      const languages = [['auto', 'Detect'], ['en', 'English'], ['hi', 'Hindi']];
      const group = h('div', { class: 'segmented', role: 'group', 'aria-label': 'Spoken language' });
      const draw = () => {
        group.replaceChildren(...languages.map(([value, label]) => h('button', {
          type: 'button', 'aria-pressed': String(prefs().language === value),
          onClick: () => { savePrefs({ language: value }); draw(); },
        }, label)));
      };
      draw();
      const box = h('input', { type: 'checkbox', checked: current.readAloud, disabled: !status.speak.ok,
        onChange: (e) => savePrefs({ readAloud: e.target.checked }) });
      return h('div', { class: 'field' },
        h('span', null, 'Spoken language'), group,
        h('label', { class: 'voice-check' }, box, ' Read every answer aloud, not only answers to spoken questions'),
        h('small', null, status.listen.ok || status.speak.ok
          ? 'Your voice and the answers go only to the speech services on this hospital’s own servers, and are not kept.'
          : 'Speech is not set up on this server, so SOMA answers in writing only.'));
    },
  });

  api.get('/api/voice/status').then((result) => {
    status = result;
    if (status.listen.ok && window.MediaRecorder && navigator.mediaDevices) {
      registry.composerActions.add({ id: 'voice', icon: 'mic', label: 'Ask by speaking', order: 20, run: toggleRecording });
    }
  }).catch(() => {});
}
