// Bolo: live transcription in the browser (Web Speech API) + transcript history over the REST API.
const $ = (s) => document.querySelector(s);
const api = (path, opts = {}) =>
  fetch('api/' + path, { headers: { 'Content-Type': 'application/json' }, ...opts }).then(async (r) => {
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
    return r.status === 204 ? null : r.json();
  });

const els = {
  mic: $('#mic'), langs: $('.langs'), status: $('#status'), timer: $('#timer'), warn: $('#warn'),
  live: $('#live'), final: $('#live .final'), interim: $('#live .interim'),
  list: $('#list'), empty: $('#empty'), count: $('#count'), search: $('#search'),
  credits: $('#credits'), creditsText: $('#credits .credits-text'),
  editor: $('#editor'), editTitle: $('#edit-title'), editText: $('#edit-text'), toast: $('#toast'),
};
const LANG_NAMES = { 'hi-IN': 'Hinglish', 'en-IN': 'English', 'en-US': 'English', 'mr-IN': 'Marathi', 'kn-IN': 'Kannada', 'ta-IN': 'Tamil', 'te-IN': 'Telugu' };
let lang = 'hi-IN';

// ---------- language pills ----------
els.langs.addEventListener('click', (e) => {
  const b = e.target.closest('button[data-lang]');
  if (!b || recording) return;
  lang = b.dataset.lang;
  els.langs.querySelectorAll('button').forEach((x) => x.setAttribute('aria-checked', String(x === b)));
});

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
  els.mic.disabled = out;
  if (out && !recording) setStatus('You have used today\'s free recording time');
}

// ---------- live transcription ----------
const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
let rec = null, recording = false, finalText = '', startedAt = 0, tick = null;

function warn(msg) { els.warn.textContent = msg; els.warn.hidden = !msg; }
function setStatus(msg) { els.status.textContent = msg; }

function render(interim = '') {
  els.final.textContent = finalText;
  els.interim.textContent = interim ? (finalText ? ' ' : '') + interim : '';
  els.live.classList.toggle('has-words', Boolean(finalText || interim));
}

function makeRecognizer() {
  const r = new Recognition();
  r.lang = lang;
  r.continuous = true;
  r.interimResults = true;
  r.onresult = (e) => {
    let interim = '';
    for (let i = e.resultIndex; i < e.results.length; i++) {
      const t = e.results[i][0].transcript.trim();
      if (e.results[i].isFinal) finalText = (finalText + ' ' + t).trim();
      else interim += t + ' ';
    }
    render(interim.trim());
  };
  r.onerror = (e) => {
    if (e.error === 'no-speech' || e.error === 'aborted') return;
    if (e.error === 'not-allowed' || e.error === 'service-not-allowed') warn('Microphone access is blocked. Allow it from the address bar and try again.');
    else if (e.error === 'network') warn('The speech service could not be reached. Check your connection.');
    else warn('Recognition error: ' + e.error);
    stop(false);
  };
  // The browser ends a session after a pause or about a minute; keep listening until the user presses stop.
  r.onend = () => { if (recording) { try { r.start(); } catch { /* already started */ } } };
  return r;
}

// Microphone level for the pulsing ring (purely visual; recognition works without it).
let meter = null;
async function startMeter() {
  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    const ctx = new AudioContext();
    const analyser = ctx.createAnalyser(); analyser.fftSize = 512;
    ctx.createMediaStreamSource(stream).connect(analyser);
    const buf = new Uint8Array(analyser.fftSize);
    const loop = () => {
      analyser.getByteTimeDomainData(buf);
      let sum = 0; for (const v of buf) sum += ((v - 128) / 128) ** 2;
      els.mic.style.setProperty('--level', Math.min(1, Math.sqrt(sum / buf.length) * 5).toFixed(3));
      meter.raf = requestAnimationFrame(loop);
    };
    meter = { stream, ctx, raf: 0 }; loop();
  } catch { /* no meter, no problem */ }
}
function stopMeter() {
  if (!meter) return;
  cancelAnimationFrame(meter.raf); meter.stream.getTracks().forEach((t) => t.stop()); meter.ctx.close();
  meter = null; els.mic.style.setProperty('--level', 0);
}

function start() {
  if (!Recognition) return warn('Live transcription needs Chrome, Edge or Safari.');
  if (usage && (usage.remaining_seconds <= 0 || usage.saves >= usage.limit_saves)) return drawCredits();
  warn('');
  finalText = ''; render();
  rec = makeRecognizer();
  try { rec.start(); } catch (err) { return warn(String(err)); }
  recording = true; startedAt = Date.now();
  els.mic.classList.add('on'); els.mic.setAttribute('aria-pressed', 'true'); els.mic.setAttribute('aria-label', 'Stop and save');
  els.langs.querySelectorAll('button').forEach((b) => (b.disabled = true));
  setStatus('Listening · tap to stop and save');
  els.timer.hidden = false; els.timer.textContent = '0:00';
  tick = setInterval(() => {
    const ms = Date.now() - startedAt;
    els.timer.textContent = fmtDur(ms);
    drawCredits(ms / 1000);
    if (usage && ms / 1000 >= usage.remaining_seconds) { stop(); setTimeout(() => warn('Recording stopped: that was the last of today\'s free minutes.'), 0); }
  }, 250);
  startMeter();
}

async function stop(save = true) {
  recording = false;
  clearInterval(tick); stopMeter();
  els.mic.classList.remove('on'); els.mic.setAttribute('aria-pressed', 'false'); els.mic.setAttribute('aria-label', 'Start recording');
  els.langs.querySelectorAll('button').forEach((b) => (b.disabled = false));
  els.timer.hidden = true;
  if (rec) {
    // Wait for the last result to arrive before saving.
    await new Promise((done) => { rec.onend = done; try { rec.stop(); } catch { done(); } setTimeout(done, 1500); });
    rec = null;
  }
  const leftover = els.interim.textContent.trim();
  if (leftover) finalText = (finalText + ' ' + leftover).trim();
  render();
  if (!save) return setStatus('Tap to start speaking');
  if (!finalText) return setStatus('Nothing was heard · tap to try again');
  setStatus('Saving…');
  try {
    await api('transcripts', { method: 'POST', body: JSON.stringify({ text: finalText, language: lang, duration_ms: Date.now() - startedAt }) });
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
  const tag = document.createElement('span'); tag.className = 'tag'; tag.textContent = LANG_NAMES[t.language] || t.language;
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
    iconButton('play', 'Listen', () => speak(t)),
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

// Text to speech with the browser's own voices.
function speak(t) {
  if (!('speechSynthesis' in window)) return warn('This browser cannot read text aloud.');
  speechSynthesis.cancel();
  const u = new SpeechSynthesisUtterance(t.text);
  u.lang = t.language;
  const voice = speechSynthesis.getVoices().find((v) => v.lang.replace('_', '-') === t.language);
  if (voice) u.voice = voice;
  speechSynthesis.speak(u);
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

if (!Recognition) warn('Live transcription needs Chrome, Edge or Safari. You can still browse and edit saved transcripts.');
loadHistory();
loadUsage();
