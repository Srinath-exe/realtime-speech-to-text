// Bolo console. The microphone is streamed to the server over a WebSocket (16 kHz PCM from an AudioWorklet).
//   Transcribe:   /ws/transcribe → live text from open-source Whisper on our GPU.
//   Conversation: /ws/converse   → what you said, the LLM's reply as it's written, and its voice as PCM frames
//                 (Piper), which we schedule on an AudioContext and cut off the moment the server says "interrupted".
// Every event lands in the timeline; per-turn timings fill the latency table; finished sessions are saved over REST.
const $ = (id) => document.getElementById(id);
const api = (path, opts = {}) =>
  fetch('api/' + path, { headers: { 'Content-Type': 'application/json' }, ...opts }).then(async (r) => {
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
    return r.status === 204 ? null : r.json();
  });
const DEVANAGARI = /[ऀ-ॿ]/, LATIN = /[A-Za-z]/;
const langLabel = (text) => {
  text = text.replace(/^(You|Bolo): /gm, '');
  const d = DEVANAGARI.test(text), l = LATIN.test(text);
  return d && l ? 'Hinglish' : d ? 'Hindi' : l ? 'English' : '';
};
const fmtDur = (ms) => { const s = Math.max(0, Math.round(ms / 1000)); return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`; };
const fmtMs = (v) => (v == null ? '–' : v >= 10000 ? (v / 1000).toFixed(1) + ' s' : v + ' ms');
const msClass = (v, good, ok) => (v == null ? '' : v <= good ? 'ok' : v <= ok ? 'warn' : 'bad');

// ---------- timeline ----------
const feed = $('feed');
let t0 = Date.now();
const stamp = () => { const s = (Date.now() - t0) / 1000; return `${Math.floor(s / 60)}:${(s % 60).toFixed(1).padStart(4, '0')}`; };
function add(cls, tag, text) {
  if (feed.querySelector('.empty')) feed.textContent = '';
  const el = document.createElement('div');
  el.className = 'ev ' + cls;
  el.innerHTML = '<span class="t"></span><span class="tag"></span><span class="body"></span>';
  el.children[0].textContent = stamp(); el.children[1].textContent = tag; el.children[2].textContent = text;
  const stick = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 40;
  feed.append(el);
  if (stick) feed.scrollTop = feed.scrollHeight;
  return el;
}
const metricsOn = () => $('showMetrics').checked;

// ---------- server capabilities ----------
let config = null;
async function loadConfig() {
  try { config = await api('config'); } catch { config = {}; }
  const llm = $('llm');
  llm.replaceChildren(...(config.llms || []).map((m) => new Option(m.label + ' · Cerebras', m.id)));
  if (!config.conversation) {
    $('mode').value = 'transcribe';
    $('mode').options[0].disabled = true;
    llm.append(new Option('not configured on this server', ''));
  }
  $('engines').textContent = config.stt ? 'online' : 'offline';
  if (!config.stt) { $('go').disabled = true; add('error', 'offline', 'Speech to text is not configured on this server.'); }
  modeChanged();
}
function modeChanged() {
  const conv = $('mode').value === 'conversation';
  document.body.classList.toggle('transcribe', !conv);
  $('llm-field').hidden = $('tts-field').hidden = !conv;
  if (!session) $('go').textContent = conv ? 'Start conversation' : 'Start transcribing';
}
$('mode').addEventListener('change', modeChanged);

// ---------- daily credits ----------
let usage = null;
async function loadUsage() {
  try { usage = await api('usage'); } catch { return; }
  drawCredits();
}
function drawCredits(spent = 0) {
  if (!usage) return;
  const left = Math.max(0, usage.remaining_seconds - spent);
  const out = left <= 0 || usage.saves >= usage.limit_saves;
  $('credits').innerHTML = out ? `free today: <b>used up</b> · back in ${Math.ceil(usage.resets_in_seconds / 3600)} h`
    : `free today: <b>${fmtDur(left * 1000)}</b> of ${usage.limit_seconds / 60} min`;
  $('credits').classList.toggle('low', left < 60);
  if (!session) $('go').disabled = out || !config?.stt;
}

// ---------- latency table ----------
let totals = [];
function latencyRow(m, n) {
  const tr = document.createElement('tr');
  const cells = [
    [n, ''], [fmtMs(m.eou_ms), ''], [fmtMs(m.stt_ms), msClass(m.stt_ms, 600, 1500)],
    [fmtMs(m.llm_ms), msClass(m.llm_ms, 500, 1000)], [fmtMs(m.tts_ms), msClass(m.tts_ms, 400, 900)],
    [fmtMs(m.total_ms), msClass(m.total_ms, 1500, 2500)],
  ];
  for (const [v, c] of cells) { const td = document.createElement('td'); td.textContent = v; td.className = c; tr.append(td); }
  if (m.gpu_ms != null) tr.children[2].title = `GPU ${m.gpu_ms} ms, the rest is network and queueing`;
  $('lat').append(tr);
  if (m.total_ms != null) totals.push(m.total_ms);
  if (totals.length) {
    const avg = Math.round(totals.reduce((a, b) => a + b, 0) / totals.length);
    $('avg').innerHTML = `avg <b class="${msClass(avg, 1500, 2500)}">${fmtMs(avg)}</b>`;
  }
  if (metricsOn()) {
    const parts = [`end of turn ${fmtMs(m.eou_ms)}`, `STT ${fmtMs(m.stt_ms)} (GPU ${fmtMs(m.gpu_ms)})`];
    if (m.llm_ms !== undefined) parts.push(`${m.llm} 1st token ${fmtMs(m.llm_ms)}`, `TTS 1st audio ${fmtMs(m.tts_ms)}`);
    parts.push(`total ${fmtMs(m.total_ms)}`);
    if (m.audio_ms) parts.push(`${(m.audio_ms / 1000).toFixed(1)} s of speech`);
    add('metric', 'latency', parts.join(' · '));
  }
}

// ---------- audio out (conversation) ----------
const player = { ctx: null, at: 0, sources: new Set() };
function play(buf) {
  const ctx = player.ctx; if (!ctx) return;
  const pcm = new Int16Array(buf), f = new Float32Array(pcm.length);
  for (let i = 0; i < pcm.length; i++) f[i] = pcm[i] / 32768;
  const ab = ctx.createBuffer(1, f.length, config.tts_rate || 22050);
  ab.copyToChannel(f, 0);
  const src = ctx.createBufferSource(); src.buffer = ab; src.connect(ctx.destination);
  player.at = Math.max(player.at, ctx.currentTime + 0.03);
  src.start(player.at); player.at += ab.duration;
  player.sources.add(src); src.onended = () => player.sources.delete(src);
}
function silence() {
  player.sources.forEach((s) => { try { s.stop(); } catch {} });
  player.sources.clear(); player.at = 0;
}
const botTalking = () => player.ctx && player.at > player.ctx.currentTime;

// ---------- microphone in ----------
async function openMic(stream) {
  // Ask for 16 kHz (what Whisper reads); browsers that refuse get their own rate, resampled in the worklet.
  let ctx, source;
  try { ctx = new AudioContext({ sampleRate: 16000 }); source = ctx.createMediaStreamSource(stream); }
  catch { ctx?.close(); ctx = new AudioContext(); source = ctx.createMediaStreamSource(stream); }
  await ctx.audioWorklet.addModule('static/capture-worklet.js');
  const node = new AudioWorkletNode(ctx, 'capture');
  source.connect(node); node.connect(ctx.destination); // the node outputs silence; connecting keeps it running
  return { ctx, node };
}

// ---------- a session ----------
let session = null;
const setChip = (id, text, hot = false) => { $(id).textContent = text; $(id).classList.toggle('speaking', hot); };

async function start() {
  if (session || !config?.stt) return;
  const mode = $('mode').value, llm = $('llm').value;
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
  } catch { return add('error', 'mic', 'Microphone access is blocked. Allow it from the address bar and try again.'); }

  t0 = Date.now(); feed.textContent = ''; $('lat').textContent = ''; totals = []; $('avg').textContent = 'avg –';
  const s = { mode, stream, ready: false, queued: [], done: null, turns: [], text: '', bot: null, interim: null, language: null, started: Date.now() };
  session = s;
  if (mode === 'conversation') { player.ctx = new AudioContext(); player.at = 0; }
  $('go').textContent = 'Stop & save'; $('go').className = 'end'; $('mode').disabled = $('llm').disabled = true;
  add('state', 'mic', mode === 'conversation'
    ? `microphone on · conversation with ${$('llm').selectedOptions[0]?.textContent || 'the LLM'}`
    : 'microphone on · transcribing');

  const path = mode === 'conversation' ? 'ws/converse?llm=' + encodeURIComponent(llm) : 'ws/transcribe';
  const u = new URL(path, location.href); u.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
  s.ws = new WebSocket(u); s.ws.binaryType = 'arraybuffer';
  s.ws.onmessage = (e) => (typeof e.data === 'string' ? onEvent(s, JSON.parse(e.data)) : play(e.data));
  s.ws.onclose = () => { s.done?.(); if (session === s) stop(); };

  try { Object.assign(s, await openMic(stream)); }
  catch (err) { add('error', 'mic', 'Could not open the microphone: ' + err.message); return stop(); }
  if (session !== s) { s.ctx.close(); return; } // stopped while the audio was starting
  s.node.port.onmessage = ({ data }) => {
    if (s.ready && s.ws.readyState === WebSocket.OPEN) s.ws.send(data.pcm);
    else if (!s.ready && s.queued.length < 30) s.queued.push(data.pcm); // keep the first 3 s while connecting
  };
  s.tick = setInterval(() => {
    const ms = Date.now() - s.started;
    $('clock').hidden = false; $('clock').textContent = fmtDur(ms); drawCredits(ms / 1000);
    if (s.mode === 'conversation') setChip('botState', botTalking() ? 'speaking' : s.thinking ? 'thinking' : 'listening', botTalking());
  }, 200);
}

function onEvent(s, m) {
  switch (m.type) {
    case 'ready':
      s.ready = true; s.queued.forEach((f) => s.ws.send(f)); s.queued = [];
      add('state', 'ready', 'connected · speak whenever you like'); setChip('userState', 'silent');
      break;
    case 'status': if (m.message) add('state', 'gpu', m.message); break;
    case 'note': add('state', 'note', m.text); break;
    case 'vad': setChip('userState', m.speaking ? 'speaking' : 'silent', m.speaking); break;
    case 'partial':
      if (!m.text) { s.interim?.remove(); s.interim = null; break; }
      if (!s.interim) s.interim = add('stt', 'stt', '');
      s.interim.lastChild.textContent = m.text; feed.append(s.interim);
      break;
    case 'transcript': // transcribe mode: a finished utterance
      s.interim?.remove(); s.interim = null;
      if (m.text.trim()) { add('user', 'text', m.text.trim()); s.text += m.text; if (m.language) s.language = m.language; }
      break;
    case 'user':
      s.interim?.remove(); s.interim = null;
      add('user', 'you', m.text); s.turns.push({ role: 'user', text: m.text }); s.thinking = true;
      if (m.language) s.language = m.language;
      break;
    case 'bot':
      if (!s.bot) { s.bot = { el: add('bot', 'bolo', ''), text: '' }; }
      s.bot.text += m.text; s.bot.el.lastChild.textContent = s.bot.text; s.thinking = false;
      if (feed.scrollHeight - feed.scrollTop - feed.clientHeight < 80) feed.scrollTop = feed.scrollHeight;
      break;
    case 'bot_done':
      s.thinking = false;
      if (s.bot) {
        if (m.interrupted) { const c = document.createElement('span'); c.className = 'cut'; c.textContent = '  (cut off)'; s.bot.el.lastChild.append(c); }
        s.turns.push({ role: 'bot', text: s.bot.text.trim() + (m.interrupted ? ' …' : '') });
        if (metricsOn() && m.tokens) add('metric', 'llm', `${m.tokens} tokens`);
      }
      s.lastBot = s.bot?.el; s.bot = null;
      break;
    case 'interrupted': {
      const wasTalking = botTalking();
      silence(); add('state', 'barge-in', 'you started talking, so Bolo stopped');
      const last = s.turns[s.turns.length - 1];
      if (wasTalking && !s.bot && s.lastBot && last?.role === 'bot' && !last.text.endsWith('…')) {
        last.text += ' …';   // its text was all written, but not all of it was heard
        const c = document.createElement('span'); c.className = 'cut'; c.textContent = '  (cut off)'; s.lastBot.lastChild.append(c);
      }
      break;
    }
      break;
    case 'metrics': latencyRow(m, m.turn ?? $('lat').children.length + 1); break;
    case 'limit': add('error', 'limit', 'Stopped: that was the last of today\'s free minutes.'); stop(); break;
    case 'error': add('error', 'error', m.message); break;
    case 'done': add('state', 'closed', `session closed · ${m.seconds} s of audio charged`); s.done?.(); break;
  }
}

async function stop() {
  const s = session;
  if (!s) return;
  session = null;
  clearInterval(s.tick);
  $('go').textContent = 'Finishing…'; $('go').disabled = true;
  s.stream.getTracks().forEach((t) => t.stop());
  s.ctx?.close();
  if (s.ws.readyState === WebSocket.OPEN) {
    s.ws.send('stop'); // the server answers "done" once the last words are transcribed
    await new Promise((resolve) => { s.done = resolve; setTimeout(resolve, 35000); });
  }
  s.ws.close();
  silence(); player.ctx?.close(); player.ctx = null;
  setChip('userState', '–'); setChip('botState', '–');
  $('go').className = ''; $('mode').disabled = $('llm').disabled = false; $('clock').hidden = true;
  modeChanged();

  let text, kind;
  if (s.mode === 'conversation') {
    if (s.bot) s.turns.push({ role: 'bot', text: s.bot.text.trim() + ' …' });
    kind = 'conversation';
    text = s.turns.filter((t) => t.text).map((t) => (t.role === 'user' ? 'You: ' : 'Bolo: ') + t.text).join('\n');
  } else {
    kind = 'transcript';
    text = (s.text + ' ' + (s.interim?.lastChild.textContent || '')).trim();
  }
  if (!text) { add('state', 'saved', 'nothing was heard, so nothing was saved'); return loadUsage(); }
  try {
    const lang = DEVANAGARI.test(text) ? 'hi-IN' : 'en-IN';
    const t = await api('transcripts', { method: 'POST', body: JSON.stringify({ kind, text, language: lang, duration_ms: Date.now() - s.started }) });
    add('saved', 'saved', `saved to PostgreSQL as #${t.id} · “${t.title}”`);
    loadHistory();
  } catch (err) { add('error', 'save', 'Not saved: ' + err.message); }
  loadUsage();
}

$('go').addEventListener('click', () => (session ? stop() : start()));

// ---------- transcripts (CRUD) ----------
function fmtWhen(iso) {
  const d = new Date(iso), mins = Math.round((Date.now() - d) / 60000);
  if (mins < 1) return 'just now';
  if (mins < 60) return `${mins} min ago`;
  if (mins < 24 * 60) return `${Math.round(mins / 60)} h ago`;
  return d.toLocaleDateString(undefined, { day: 'numeric', month: 'short' });
}
let items = [], editing = null, pendingDelete = null, playing = null;

async function loadHistory() {
  const q = $('search').value.trim();
  try { items = await api('transcripts' + (q ? '?q=' + encodeURIComponent(q) : '')); }
  catch (err) { $('records').innerHTML = '<div class="empty"></div>'; $('records').firstChild.textContent = 'Could not load: ' + err.message; return; }
  drawHistory();
}
function drawHistory() {
  const shown = items.filter((t) => t.id !== pendingDelete?.t.id);
  $('count').textContent = shown.length ? `${shown.length}` : '';
  if (!shown.length) {
    $('records').innerHTML = `<div class="empty">${$('search').value.trim() ? 'Nothing matches.' : 'Nothing saved yet. Every session is saved here when you stop it.'}</div>`;
    return;
  }
  $('records').replaceChildren(...shown.map(record));
}
function button(label, onClick, cls = '') {
  const b = document.createElement('button'); b.type = 'button'; b.textContent = label; b.className = cls; b.onclick = onClick; return b;
}
function record(t) {
  const el = document.createElement('div'); el.className = 'rec';
  const head = document.createElement('div'); head.className = 'rec-head';
  const title = document.createElement('b'); title.textContent = `#${t.id} ${t.title}`;
  const meta = document.createElement('small');
  meta.textContent = [t.kind, langLabel(t.text), fmtDur(t.duration_ms), fmtWhen(t.created_at)].filter(Boolean).join(' · ') + (t.updated_at !== t.created_at ? ' · edited' : '');
  head.append(title, meta);
  const body = document.createElement('div'); body.className = 'text';
  if (t.kind === 'conversation') {
    for (const line of t.text.split('\n')) {
      const m = line.match(/^(You|Bolo): (.*)$/);
      const row = document.createElement('div');
      if (m) { const w = document.createElement('span'); w.className = m[1] === 'You' ? 'who-user' : 'who-bot'; w.textContent = m[1].toUpperCase() + '  '; row.append(w, m[2]); }
      else row.textContent = line;
      body.append(row);
    }
  } else body.textContent = t.text;
  const actions = document.createElement('div'); actions.className = 'rec-actions';
  actions.append(
    button('listen', (e) => speak(t, e.currentTarget)),
    button('copy', (e) => navigator.clipboard.writeText(t.text).then(() => { e.currentTarget.textContent = 'copied'; })),
    button('edit', () => openEditor(t)),
    button('delete', () => remove(t), 'danger'),
  );
  el.append(head, body, actions);
  return el;
}

// Read aloud: a WAV made on the server by Piper. Pressing again stops it.
async function speak(t, btn) {
  const again = playing?.id === t.id;
  if (playing) { playing.audio.pause(); playing.btn.textContent = 'listen'; playing.btn.classList.remove('on'); URL.revokeObjectURL(playing.url); playing = null; }
  if (again) return;
  btn.textContent = 'loading…';
  try {
    const r = await fetch(`api/transcripts/${t.id}/speech`);
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
    const url = URL.createObjectURL(await r.blob()), audio = new Audio(url);
    playing = { id: t.id, audio, btn, url };
    btn.textContent = 'stop'; btn.classList.add('on');
    audio.onended = () => { btn.textContent = 'listen'; btn.classList.remove('on'); URL.revokeObjectURL(url); if (playing?.audio === audio) playing = null; };
    await audio.play();
  } catch (err) { btn.textContent = 'listen'; add('error', 'tts', 'Could not read aloud: ' + err.message); }
}

function openEditor(t) {
  editing = t; $('edit-title').value = t.title; $('edit-text').value = t.text; $('editor').showModal();
}
$('editor').addEventListener('close', async () => {
  if ($('editor').returnValue !== 'save' || !editing) return;
  try {
    await api('transcripts/' + editing.id, { method: 'PUT', body: JSON.stringify({ title: $('edit-title').value, text: $('edit-text').value }) });
    loadHistory();
  } catch (err) { add('error', 'edit', 'Could not update: ' + err.message); }
  editing = null;
});

// Delete with a few seconds to undo, instead of a confirm box.
async function commitDelete() {
  if (!pendingDelete) return;
  const { t, timer } = pendingDelete; clearTimeout(timer); pendingDelete = null; $('toast').hidden = true;
  try { await api('transcripts/' + t.id, { method: 'DELETE' }); } catch (err) { add('error', 'delete', 'Could not delete: ' + err.message); }
  loadHistory();
}
async function remove(t) {
  await commitDelete();
  pendingDelete = { t, timer: setTimeout(commitDelete, 5000) };
  $('toast').querySelector('span').textContent = `#${t.id} deleted`;
  $('toast').hidden = false;
  drawHistory();
}
$('toast').querySelector('button').addEventListener('click', () => {
  if (!pendingDelete) return;
  clearTimeout(pendingDelete.timer); pendingDelete = null; $('toast').hidden = true; drawHistory();
});
window.addEventListener('pagehide', () => { if (pendingDelete) fetch('api/transcripts/' + pendingDelete.t.id, { method: 'DELETE', keepalive: true }); });

let searchTimer;
$('search').addEventListener('input', () => { clearTimeout(searchTimer); searchTimer = setTimeout(loadHistory, 250); });

loadConfig().then(loadUsage);
loadHistory();
