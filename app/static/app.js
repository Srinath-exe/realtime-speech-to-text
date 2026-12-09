// Bolo. The microphone is streamed to the server over a WebSocket (16 kHz PCM from an AudioWorklet).
//   Talk:        /ws/converse   → what you said, the reply as it's written, and its voice as PCM frames (Piper),
//                scheduled on an AudioContext and cut off the moment the server says "interrupted".
//   Transcribe:  /ws/transcribe → your words, phrase by phrase, from open-source Whisper on our GPU.
// The card flips to a diagram of the pipeline, where each part lights up while it works.
// Finished sessions are saved over the REST API and listed below.
const $ = (s) => document.querySelector(s);
const api = (path, opts = {}) =>
  fetch('api/' + path, { headers: { 'Content-Type': 'application/json' }, ...opts }).then(async (r) => {
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
    return r.status === 204 ? null : r.json();
  });
const els = {
  mic: $('#mic'), status: $('#status'), timer: $('#timer'), chat: $('#chat'), placeholder: $('#placeholder'),
  flip: $('#flip'), list: $('#list'), empty: $('#empty'), count: $('#count'), search: $('#search'),
  credits: $('#credits'), creditsText: $('#credits .credits-text'),
  editor: $('#editor'), editTitle: $('#edit-title'), editText: $('#edit-text'), toast: $('#toast'),
};
const DEVANAGARI = /[ऀ-ॿ]/, LATIN = /[A-Za-z]/;
function langLabel(text) {
  text = text.replace(/^(You|Bolo): /gm, '');
  const d = DEVANAGARI.test(text), l = LATIN.test(text);
  return d && l ? 'Hinglish' : d ? 'Hindi' : l ? 'English' : 'Speech';
}
const fmtDur = (ms) => { const s = Math.max(0, Math.round(ms / 1000)); return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`; };
const fmtSec = (ms) => (ms / 1000).toFixed(1) + ' s';
const setStatus = (msg) => { els.status.textContent = msg; };

// ---------- mode ----------
let mode = 'conversation', config = null;
const PLACEHOLDER = {
  conversation: 'Ask anything. “Bangalore mein ghoomne ki koi achhi jagah batao?”',
  transcribe: '“Kal subah ki meeting ke liye mujhe ek reminder chahiye.”',
};
function setMode(m) {
  if (session) return;
  mode = m;
  document.querySelectorAll('.modes button').forEach((b) => b.setAttribute('aria-selected', String(b.dataset.mode === m)));
  els.flip.classList.toggle('transcribe-mode', m === 'transcribe');
  els.placeholder.textContent = PLACEHOLDER[m];
  setStatus(m === 'conversation' ? 'Tap to start talking' : 'Tap to start transcribing');
}
document.querySelectorAll('.modes button').forEach((b) => b.addEventListener('click', () => setMode(b.dataset.mode)));
document.querySelectorAll('[data-flip]').forEach((b) => b.addEventListener('click', () => els.flip.classList.toggle('flipped')));

async function loadConfig() {
  try { config = await api('config'); } catch { config = {}; }
  if (!config.conversation) { $('.modes [data-mode="conversation"]').disabled = true; setMode('transcribe'); }
  if (!config.stt) { els.mic.disabled = true; setStatus('Speech is offline right now'); }
  drawCredits();
}

// ---------- the diagram: light a part while it works ----------
const EDGE = { you: 'e-you', browser: 'e-ws', whisper: 'e-whisper', llm: 'e-llm', piper: 'e-piper', db: 'e-db' };
const lit = new Set(), pulses = {};
function light(part, on) {
  on ? lit.add(part) : lit.delete(part);
  drawLights();
}
function pulse(part, ms = 600) {
  clearTimeout(pulses[part]);
  light(part, true);
  pulses[part] = setTimeout(() => light(part, false), ms);
}
function drawLights() {
  const active = new Set(lit);
  if (botTalking()) active.add('browser').add('you');
  if (['whisper', 'llm', 'piper', 'db'].some((p) => active.has(p)) || active.has('you')) active.add('server');
  if (active.has('you')) active.add('browser');
  for (const part of ['you', 'browser', 'server', 'whisper', 'llm', 'piper', 'db']) {
    document.getElementById('n-' + part)?.classList.toggle('on', active.has(part));
    if (EDGE[part]) document.getElementById(EDGE[part]).classList.toggle('on', active.has(part));
  }
}
function lightsOff() { lit.clear(); Object.values(pulses).forEach(clearTimeout); drawLights(); }

// ---------- chat ----------
function clearChat() { els.chat.replaceChildren(els.placeholder); els.placeholder.hidden = false; }
function bubble(cls, text = '') {
  els.placeholder.hidden = true;
  const b = document.createElement('div'); b.className = 'bubble ' + cls; b.textContent = text;
  els.chat.append(b); scrollChat();
  return b;
}
function note(text, after, align = 'end') {
  const n = document.createElement('div'); n.className = 'note'; n.style.alignSelf = 'flex-' + align; n.textContent = text;
  after ? after.after(n) : els.chat.append(n); scrollChat();
}
function scrollChat() { els.chat.scrollTop = els.chat.scrollHeight; }

// ---------- daily credits ----------
let usage = null;
async function loadUsage() {
  try { usage = await api('usage'); } catch { return; }
  drawCredits();
}
function drawCredits(spent = 0) {
  if (!usage) return;
  const left = Math.max(0, usage.remaining_seconds - spent), savesLeft = usage.limit_saves - usage.saves;
  els.credits.hidden = false;
  els.credits.style.setProperty('--left', (100 * left / usage.limit_seconds).toFixed(1) + '%');
  els.credits.classList.toggle('low', left < 60 || savesLeft <= 3);
  const out = !session && (left <= 0 || savesLeft <= 0);
  els.creditsText.textContent = out ? `Daily limit reached · back in ${Math.ceil(usage.resets_in_seconds / 3600)} h`
    : `${fmtDur(left * 1000)} of ${usage.limit_seconds / 60} free minutes left today`;
  if (session) return;
  els.mic.disabled = out || (config && !config.stt);
  if (out) setStatus('You have used today\'s free time');
}

// ---------- reply audio ----------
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
function silence() { player.sources.forEach((s) => { try { s.stop(); } catch {} }); player.sources.clear(); player.at = 0; }
const botTalking = () => Boolean(player.ctx && player.at > player.ctx.currentTime);

// ---------- microphone ----------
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

async function start() {
  if (session || !config?.stt) return;
  if (usage && (usage.remaining_seconds <= 0 || usage.saves >= usage.limit_saves)) return drawCredits();
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
  } catch { return setStatus('Microphone access is blocked. Allow it from the address bar and try again.'); }

  clearChat();
  const s = { mode, stream, ready: false, queued: [], done: null, turns: [], text: '', bot: null, interim: null, started: Date.now() };
  session = s;
  if (mode === 'conversation') { player.ctx = new AudioContext(); player.at = 0; }
  els.mic.classList.add('on'); els.mic.setAttribute('aria-pressed', 'true'); els.mic.setAttribute('aria-label', 'Stop and save');
  document.querySelectorAll('.modes button').forEach((b) => { b.disabled = true; });
  setStatus('Connecting…');

  const u = new URL(mode === 'conversation' ? 'ws/converse' : 'ws/transcribe', location.href);
  u.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
  s.ws = new WebSocket(u); s.ws.binaryType = 'arraybuffer';
  s.ws.onmessage = (e) => {
    if (typeof e.data !== 'string') { pulse('piper', 300); play(e.data); return; }
    onEvent(s, JSON.parse(e.data));
  };
  s.ws.onclose = () => { s.done?.(); if (session === s) stop(); };

  try { Object.assign(s, await openMic(stream)); }
  catch (err) { setStatus('Could not open the microphone: ' + err.message); return stop(); }
  if (session !== s) { s.ctx.close(); return; } // stopped while the audio was starting
  s.node.port.onmessage = ({ data }) => {
    const level = Math.min(1, data.level * 6);
    els.mic.style.setProperty('--level', level.toFixed(3));
    if (level > 0.12) pulse('you', 250);
    if (s.ready && s.ws.readyState === WebSocket.OPEN) s.ws.send(data.pcm);
    else if (!s.ready && s.queued.length < 30) s.queued.push(data.pcm); // keep the first 3 s while connecting
  };
  s.tick = setInterval(() => {
    const ms = Date.now() - s.started;
    els.timer.hidden = false; els.timer.textContent = fmtDur(ms); drawCredits(ms / 1000);
    if (s.ready) setStatus(botTalking() ? 'Bolo is speaking · talk to interrupt' : s.thinking ? 'Bolo is thinking…' : 'Listening · tap to end');
    drawLights();
  }, 200);
}

function onEvent(s, m) {
  switch (m.type) {
    case 'ready':
      s.ready = true; s.queued.forEach((f) => s.ws.send(f)); s.queued = [];
      break;
    case 'status':
      if (m.message) { setStatus(m.message); light('whisper', true); } else light('whisper', false);
      break;
    case 'vad':
      if (!m.speaking) pulse('whisper', 3000); // the phrase is finished: Whisper is writing it down
      break;
    case 'partial':
      pulse('whisper');
      if (!m.text) { s.interim?.remove(); s.interim = null; break; }
      if (!s.interim) s.interim = bubble('user interim');
      s.interim.textContent = m.text; els.chat.append(s.interim); scrollChat();
      break;
    case 'transcript': { // transcribe mode: one finished phrase
      light('whisper', false);
      s.interim?.remove(); s.interim = null;
      const text = m.text.trim();
      if (text) { s.last = bubble('user', text); s.text += text + ' '; }
      break;
    }
    case 'user':
      light('whisper', false); light('llm', true);
      s.interim?.remove(); s.interim = null;
      bubble('user', m.text); s.turns.push({ role: 'user', text: m.text });
      s.thinking = true; s.bot = { el: bubble('bot typing'), text: '' };
      break;
    case 'bot':
      if (!s.bot) s.bot = { el: bubble('bot'), text: '' };
      s.bot.el.classList.remove('typing'); s.thinking = false; light('piper', true);
      s.bot.text += m.text; s.bot.el.textContent = s.bot.text; scrollChat();
      break;
    case 'bot_done':
      s.thinking = false; light('llm', false); light('piper', false);
      if (s.bot) {
        if (!s.bot.text) s.bot.el.remove();
        else {
          if (m.interrupted) s.bot.el.classList.add('cut');
          s.turns.push({ role: 'bot', text: s.bot.text.trim() + (m.interrupted ? ' …' : '') });
          if (s.bot.latency) note(s.bot.latency, s.bot.el, 'start');
          s.lastBot = s.bot.el;
        }
      }
      s.bot = null;
      break;
    case 'interrupted': {
      const wasTalking = botTalking();
      silence();
      const last = s.turns[s.turns.length - 1];
      if (wasTalking && !s.bot && s.lastBot && last?.role === 'bot' && !last.text.endsWith('…')) {
        last.text += ' …'; s.lastBot.classList.add('cut'); // all of it was written, but not all of it was heard
      }
      break;
    }
    case 'metrics':
      if (m.total_ms == null) break;
      if (s.mode === 'conversation') {
        if (s.bot) s.bot.latency = `replied in ${fmtSec(m.total_ms)}`;
      } else if (s.last) note(`written in ${fmtSec(m.total_ms)}`, s.last);
      break;
    case 'limit': setStatus('Stopped: that was the last of today\'s free minutes.'); stop(); break;
    case 'error': note(m.message, null, 'center'); break;
    case 'done': s.done?.(); break;
  }
}

async function stop() {
  const s = session;
  if (!s) return;
  session = null;
  clearInterval(s.tick);
  els.mic.classList.remove('on'); els.mic.setAttribute('aria-pressed', 'false'); els.mic.setAttribute('aria-label', 'Start');
  els.mic.style.setProperty('--level', 0);
  els.timer.hidden = true;
  s.stream.getTracks().forEach((t) => t.stop());
  s.ctx?.close();
  silence();
  if (s.ws.readyState === WebSocket.OPEN) {
    setStatus('Finishing…');
    s.ws.send('stop'); // the server answers "done" once the last words are written down
    await new Promise((resolve) => { s.done = resolve; setTimeout(resolve, 35000); });
  }
  s.ws.close();
  player.ctx?.close(); player.ctx = null;
  document.querySelectorAll('.modes button').forEach((b) => { b.disabled = b.dataset.mode === 'conversation' && !config.conversation; });
  if (s.bot && !s.bot.text) s.bot.el.remove();

  let text, kind;
  if (s.mode === 'conversation') {
    if (s.bot?.text) s.turns.push({ role: 'bot', text: s.bot.text.trim() + ' …' });
    kind = 'conversation';
    text = s.turns.filter((t) => t.text).map((t) => (t.role === 'user' ? 'You: ' : 'Bolo: ') + t.text).join('\n');
  } else {
    kind = 'transcript';
    text = (s.text + (s.interim?.textContent || '')).trim();
  }
  lightsOff();
  if (!text) { setStatus('Nothing was heard · tap to try again'); return loadUsage(); }
  setStatus('Saving…');
  try {
    const lang = DEVANAGARI.test(text) ? 'hi-IN' : 'en-IN';
    await api('transcripts', { method: 'POST', body: JSON.stringify({ kind, text, language: lang, duration_ms: Date.now() - s.started }) });
    pulse('db', 1500);
    setStatus('Saved · tap to start again');
    loadHistory();
  } catch (err) { setStatus('Not saved: ' + err.message); }
  loadUsage();
}

els.mic.addEventListener('click', () => (session ? stop() : start()));

// ---------- history (CRUD) ----------
function fmtWhen(iso) {
  const d = new Date(iso), mins = Math.round((Date.now() - d) / 60000);
  if (mins < 1) return 'Just now';
  if (mins < 60) return `${mins} min ago`;
  if (mins < 24 * 60 && d.getDate() === new Date().getDate()) return 'Today, ' + d.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' });
  return d.toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' });
}
let items = [], editing = null, pendingDelete = null;

async function loadHistory() {
  const q = els.search.value.trim();
  try { items = await api('transcripts' + (q ? '?q=' + encodeURIComponent(q) : '')); }
  catch (err) { els.empty.hidden = false; els.empty.textContent = 'Could not load transcripts: ' + err.message; return; }
  draw();
}
function draw() {
  const q = els.search.value.trim();
  const shown = items.filter((t) => t.id !== pendingDelete?.t.id);
  els.list.replaceChildren(...shown.map(card));
  els.empty.hidden = shown.length > 0;
  els.empty.textContent = q ? 'No transcripts match your search.' : 'Nothing here yet. Your first session will appear here.';
  els.count.textContent = q ? `${shown.length} found` : `${shown.length} saved`;
}
function iconButton(icon, label, onClick, cls = '') {
  const b = document.createElement('button');
  b.className = 'icon-btn ' + cls; b.type = 'button'; b.title = label; b.setAttribute('aria-label', label);
  b.innerHTML = `<svg><use href="#i-${icon}"/></svg>`;
  b.onclick = onClick; return b;
}
function card(t) {
  const li = document.createElement('li'); li.className = 'card';
  const meta = document.createElement('div'); meta.className = 'card-meta';
  const tag = document.createElement('span'); tag.className = 'tag'; tag.textContent = langLabel(t.text);
  const kind = document.createElement('span'); kind.className = 'tag talk'; kind.textContent = 'Conversation';
  const dur = document.createElement('span'); dur.textContent = fmtDur(t.duration_ms) + (t.updated_at !== t.created_at ? ' · edited' : '');
  meta.append(...(t.kind === 'conversation' ? [kind, tag, dur] : [tag, dur]));
  const autoTitle = t.text.replace(/^You: /, '').startsWith(t.title.replace(/…$/, ''));
  const h = document.createElement('h3'); h.textContent = t.title;
  const p = document.createElement('p'); p.className = 'text';
  if (t.kind === 'conversation') {
    for (const line of t.text.split('\n')) {
      const m = line.match(/^(You|Bolo): (.*)$/), row = document.createElement('span'); row.className = 'turn';
      if (m) { const w = document.createElement('span'); w.className = 'who'; w.textContent = m[1]; row.append(w, m[2]); }
      else row.textContent = line;
      p.append(row);
    }
  } else p.textContent = t.text;
  const foot = document.createElement('div'); foot.className = 'card-foot';
  const when = document.createElement('span'); when.className = 'when'; when.textContent = fmtWhen(t.created_at);
  const actions = document.createElement('div'); actions.className = 'actions';
  actions.append(
    iconButton('play', 'Listen', (e) => speak(t, e.currentTarget)),
    iconButton('copy', 'Copy text', (e) => navigator.clipboard.writeText(t.text).then(() => {
      const b = e.currentTarget; b.classList.add('done'); setTimeout(() => b.classList.remove('done'), 1200);
    })),
    iconButton('edit', 'Edit', () => openEditor(t)),
    iconButton('trash', 'Delete', () => remove(t), 'danger'),
  );
  foot.append(when, actions);
  li.append(...(autoTitle ? [meta, p, foot] : [meta, h, p, foot]));
  return li;
}

// Read aloud: a WAV made on the server by Piper. Pressing again stops it.
let playing = null;
async function speak(t, btn) {
  const again = playing?.id === t.id;
  if (playing) { playing.audio.pause(); playing.btn.classList.remove('playing'); URL.revokeObjectURL(playing.url); playing = null; }
  if (again) return;
  btn.classList.add('busy');
  try {
    const r = await fetch(`api/transcripts/${t.id}/speech`);
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
    const url = URL.createObjectURL(await r.blob()), audio = new Audio(url);
    playing = { id: t.id, audio, btn, url };
    btn.classList.add('playing');
    audio.onended = () => { btn.classList.remove('playing'); URL.revokeObjectURL(url); if (playing?.audio === audio) playing = null; };
    await audio.play();
  } catch (err) { setStatus('Could not read aloud: ' + err.message); }
  finally { btn.classList.remove('busy'); }
}

function openEditor(t) {
  editing = t; els.editTitle.value = t.title; els.editText.value = t.text; els.editor.showModal();
}
els.editor.addEventListener('close', async () => {
  if (els.editor.returnValue !== 'save' || !editing) return;
  try {
    await api('transcripts/' + editing.id, { method: 'PUT', body: JSON.stringify({ title: els.editTitle.value, text: els.editText.value }) });
    loadHistory();
  } catch (err) { setStatus('Could not update: ' + err.message); }
  editing = null;
});

// Delete with a few seconds to undo, instead of a confirm box.
async function commitDelete() {
  if (!pendingDelete) return;
  const { t, timer } = pendingDelete; clearTimeout(timer); pendingDelete = null; els.toast.hidden = true;
  try { await api('transcripts/' + t.id, { method: 'DELETE' }); } catch (err) { setStatus('Could not delete: ' + err.message); }
  loadHistory();
}
async function remove(t) {
  await commitDelete();
  pendingDelete = { t, timer: setTimeout(commitDelete, 5000) };
  els.toast.querySelector('span').textContent = 'Transcript deleted';
  els.toast.hidden = false;
  draw();
}
els.toast.querySelector('button').addEventListener('click', () => {
  if (!pendingDelete) return;
  clearTimeout(pendingDelete.timer); pendingDelete = null; els.toast.hidden = true; draw();
});
window.addEventListener('pagehide', () => { if (pendingDelete) fetch('api/transcripts/' + pendingDelete.t.id, { method: 'DELETE', keepalive: true }); });

let searchTimer;
els.search.addEventListener('input', () => { clearTimeout(searchTimer); searchTimer = setTimeout(loadHistory, 250); });

// The transcripts panel
function showHistory(open) {
  $('#history').classList.toggle('open', open); $('#scrim').hidden = !open;
  if (open) { loadHistory(); setTimeout(() => els.search.focus({ preventScroll: true }), 300); }
}
$('#open-history').addEventListener('click', (e) => { e.preventDefault(); showHistory(true); });
$('#close-history').addEventListener('click', () => showHistory(false));
$('#scrim').addEventListener('click', () => showHistory(false));
document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !els.editor.open) showHistory(false); });

setMode('conversation');
loadConfig().then(loadUsage);
loadHistory();
