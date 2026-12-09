// Bolo: the microphone is streamed to our server over a WebSocket; the server's speech engine (Gemini Live)
// sends the words back as they are recognised. Transcripts are saved and managed over the REST API, and read
// aloud by the server's open-source TTS (Piper).
const $ = (s) => document.querySelector(s);
const api = (path, opts = {}) =>
  fetch('api/' + path, { headers: { 'Content-Type': 'application/json' }, ...opts }).then(async (r) => {
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
    return r.status === 204 ? null : r.json();
  });

const els = {
  mic: $('#mic'), status: $('#status'), timer: $('#timer'), warn: $('#warn'),
  live: $('#live'), final: $('#live .final'), interim: $('#live .interim'),
  list: $('#list'), empty: $('#empty'), count: $('#count'), search: $('#search'),
  credits: $('#credits'), creditsText: $('#credits .credits-text'), engines: $('#engines'),
  editor: $('#editor'), editTitle: $('#edit-title'), editText: $('#edit-text'), toast: $('#toast'),
};
const DEVANAGARI = /[\u0900-\u097F]/, LATIN = /[A-Za-z]/;
function langLabel(text) {
  const d = DEVANAGARI.test(text), l = LATIN.test(text);
  return d && l ? 'Hinglish' : d ? 'Hindi' : l ? 'English' : 'Speech';
}
function warn(msg) { els.warn.textContent = msg; els.warn.hidden = !msg; }
function setStatus(msg) { els.status.textContent = msg; }

// ---------- what this server runs ----------
let config = null;
async function loadConfig() {
  try { config = await api('config'); } catch { config = { stt: null, tts: null }; }
  els.engines.textContent = [config.stt && 'Speech: ' + config.stt, config.tts && 'Voice: Piper (open source)'].filter(Boolean).join(' · ');
  if (!config.stt) { els.mic.disabled = true; setStatus('Live transcription is offline right now'); }
  drawCredits();
}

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
  const out = !recording && (left <= 0 || savesLeft <= 0);
  els.creditsText.textContent = out
    ? `Daily limit reached · back in ${Math.ceil(usage.resets_in_seconds / 3600)} h`
    : `${fmtDur(left * 1000)} of ${usage.limit_seconds / 60} min left today`;
  if (recording) return;
  els.mic.disabled = out || (config && !config.stt);
  if (out) setStatus('You have used today\'s free recording time');
}

// ---------- live transcription ----------
let session = null, recording = false, text = '', language = null, startedAt = 0, tick = null;

function render() {
  els.final.textContent = text;
  els.live.classList.toggle('has-words', Boolean(text.trim() || els.interim.textContent.trim()));
}

function wsUrl() {
  const u = new URL('ws/transcribe', location.href);
  u.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
  return u;
}

async function openAudio(stream) {
  // Ask for 16 kHz (what speech engines expect); browsers that refuse get their own rate, resampled in the worklet.
  let ctx, source;
  try { ctx = new AudioContext({ sampleRate: 16000 }); source = ctx.createMediaStreamSource(stream); }
  catch { ctx?.close(); ctx = new AudioContext(); source = ctx.createMediaStreamSource(stream); }
  await ctx.audioWorklet.addModule('static/capture-worklet.js');
  const node = new AudioWorkletNode(ctx, 'capture');
  source.connect(node); node.connect(ctx.destination); // the node outputs silence; connecting keeps it running
  return { ctx, node };
}

async function start() {
  if (!config?.stt || recording) return;
  if (usage && (usage.remaining_seconds <= 0 || usage.saves >= usage.limit_saves)) return drawCredits();
  warn(''); text = ''; language = null; els.interim.textContent = ''; render();
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true } });
  } catch {
    return warn('Microphone access is blocked. Allow it from the address bar and try again.');
  }
  recording = true; startedAt = Date.now();
  els.mic.classList.add('on'); els.mic.setAttribute('aria-pressed', 'true'); els.mic.setAttribute('aria-label', 'Stop and save');
  setStatus('Connecting…');

  const s = { stream, ws: new WebSocket(wsUrl()), ready: false, queued: [], done: null };
  session = s;
  s.ws.binaryType = 'arraybuffer';
  s.ws.onmessage = (e) => {
    const m = JSON.parse(e.data);
    if (m.type === 'ready') {
      s.ready = true; s.queued.forEach((f) => s.ws.send(f)); s.queued = [];
      setStatus('Listening · tap to stop and save');
      els.timer.hidden = false;
      tick = setInterval(() => { const ms = Date.now() - startedAt; els.timer.textContent = fmtDur(ms); drawCredits(ms / 1000); }, 250);
    } else if (m.type === 'partial') {
      els.interim.textContent = m.text ? (text.trim() ? ' ' : '') + m.text : ''; render();
    } else if (m.type === 'transcript') {
      text += m.text; if (m.language) language = m.language; render();
    } else if (m.type === 'status') {
      setStatus(m.message || 'Listening · tap to stop and save');
    } else if (m.type === 'limit') {
      warn('Recording stopped: that was the last of today\'s free minutes.'); stop();
    } else if (m.type === 'error') {
      warn(m.message);
    } else if (m.type === 'done') {
      s.done?.();
    }
  };
  s.ws.onclose = () => { s.done?.(); if (session === s) stop(); };
  try { Object.assign(s, await openAudio(stream)); }
  catch (err) { warn('Could not open the microphone: ' + err.message); return stop(); }
  if (session !== s) { s.ctx.close(); return; } // stopped while the audio was starting

  s.node.port.onmessage = ({ data }) => {
    els.mic.style.setProperty('--level', Math.min(1, data.level * 6).toFixed(3));
    if (s.ready && s.ws.readyState === WebSocket.OPEN) s.ws.send(data.pcm);
    else if (!s.ready && s.queued.length < 30) s.queued.push(data.pcm); // keep the first 3 s while connecting
  };
}

async function stop() {
  const s = session;
  if (!recording || !s) return;
  recording = false; session = null;
  clearInterval(tick);
  els.mic.classList.remove('on'); els.mic.setAttribute('aria-pressed', 'false'); els.mic.setAttribute('aria-label', 'Start recording');
  els.mic.style.setProperty('--level', 0);
  els.timer.hidden = true; els.timer.textContent = '0:00';
  s.stream.getTracks().forEach((t) => t.stop());
  s.ctx?.close();
  if (s.ws.readyState === WebSocket.OPEN) {
    // Tell the server we're done and wait for the last words (it answers "done").
    setStatus('Finishing…');
    s.ws.send('stop');
    await new Promise((resolve) => { s.done = resolve; setTimeout(resolve, 35000); });
  }
  s.ws.close();
  const leftover = els.interim.textContent.trim();
  if (leftover) text += ' ' + leftover;
  els.interim.textContent = '';
  text = text.trim(); render();
  if (!text) { setStatus('Nothing was heard · tap to try again'); return loadUsage(); }
  setStatus('Saving…');
  try {
    const lang = language || (DEVANAGARI.test(text) ? 'hi-IN' : 'en-IN');
    await api('transcripts', { method: 'POST', body: JSON.stringify({ text, language: lang, duration_ms: Date.now() - startedAt }) });
    setStatus('Saved · tap to record again');
    loadHistory();
  } catch (err) { warn('Not saved: ' + err.message + ' Your text is still above, so you can copy it.'); setStatus('Not saved'); }
  loadUsage();
}

els.mic.addEventListener('click', () => (recording ? stop() : start()));

// ---------- history (CRUD) ----------
function fmtDur(ms) { const s = Math.round(ms / 1000); return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`; }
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
  catch (err) { return warn('Could not load transcripts: ' + err.message); }
  draw();
}

function draw() {
  const q = els.search.value.trim();
  const shown = items.filter((t) => t.id !== pendingDelete?.t.id);
  els.list.replaceChildren(...shown.map(card));
  els.empty.hidden = shown.length > 0;
  els.empty.textContent = q ? 'No transcripts match your search.' : 'Nothing here yet. Your first recording will appear here.';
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
  const dur = document.createElement('span'); dur.textContent = fmtDur(t.duration_ms) + (t.updated_at !== t.created_at ? ' · edited' : '');
  meta.append(tag, dur);
  // The default title is just the first words of the text: show a heading only when it says something else.
  const autoTitle = t.text.startsWith(t.title.replace(/…$/, ''));
  const h = document.createElement('h3'); h.textContent = t.title;
  const p = document.createElement('p'); p.textContent = t.text;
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

// Read aloud: WAV made on the server by Piper (open-source TTS). Pressing again stops it.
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
  } catch (err) { warn('Could not read aloud: ' + err.message); }
  finally { btn.classList.remove('busy'); }
}

function openEditor(t) {
  editing = t;
  els.editTitle.value = t.title; els.editText.value = t.text;
  els.editor.showModal();
}

els.editor.addEventListener('close', async () => {
  if (els.editor.returnValue !== 'save' || !editing) return;
  try {
    await api('transcripts/' + editing.id, { method: 'PUT', body: JSON.stringify({ title: els.editTitle.value, text: els.editText.value }) });
    loadHistory();
  } catch (err) { warn('Could not update: ' + err.message); }
  editing = null;
});

// Delete with a few seconds to undo, instead of a confirm box.
async function commitDelete() {
  if (!pendingDelete) return;
  const { t, timer } = pendingDelete; clearTimeout(timer); pendingDelete = null; els.toast.hidden = true;
  try { await api('transcripts/' + t.id, { method: 'DELETE' }); } catch (err) { warn('Could not delete: ' + err.message); }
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
// Leaving the page during the undo window still deletes.
window.addEventListener('pagehide', () => { if (pendingDelete) fetch('api/transcripts/' + pendingDelete.t.id, { method: 'DELETE', keepalive: true }); });

let searchTimer;
els.search.addEventListener('input', () => { clearTimeout(searchTimer); searchTimer = setTimeout(loadHistory, 250); });

loadHistory();
loadUsage();
loadConfig();
