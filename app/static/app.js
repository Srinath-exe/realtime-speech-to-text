// Speech to Text: live transcription in the browser (Web Speech API) + transcript history over the REST API.
const $ = (s) => document.querySelector(s);
const api = (path, opts = {}) =>
  fetch('api/' + path, { headers: { 'Content-Type': 'application/json' }, ...opts }).then(async (r) => {
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
    return r.status === 204 ? null : r.json();
  });

const els = {
  mic: $('#mic'), lang: $('#lang'), status: $('#status'), timer: $('#timer'), warn: $('#warn'),
  final: $('#live .final'), interim: $('#live .interim'),
  list: $('#list'), empty: $('#empty'), search: $('#search'),
  editor: $('#editor'), editTitle: $('#edit-title'), editText: $('#edit-text'),
};

// ---------- live transcription ----------
const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
let rec = null, recording = false, finalText = '', startedAt = 0, tick = null;

function warn(msg) { els.warn.textContent = msg; els.warn.hidden = !msg; }
function setStatus(msg) { els.status.textContent = msg; }

function render(interim = '') {
  els.final.textContent = finalText;
  els.interim.textContent = interim ? (finalText ? ' ' : '') + interim : '';
}

function makeRecognizer() {
  const r = new Recognition();
  r.lang = els.lang.value;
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
    if (e.error === 'not-allowed' || e.error === 'service-not-allowed') warn('Microphone access was blocked. Allow it in the address bar and try again.');
    else if (e.error === 'network') warn('Speech service could not be reached. Check your connection.');
    else warn('Recognition error: ' + e.error);
    stop(false);
  };
  // The browser ends a session after a pause or about a minute; keep listening until the user presses stop.
  r.onend = () => { if (recording) { try { r.start(); } catch { /* already started */ } } };
  return r;
}

function start() {
  if (!Recognition) return warn('Live transcription needs Chrome, Edge or Safari. This browser has no speech recognition.');
  warn('');
  finalText = ''; render();
  rec = makeRecognizer();
  try { rec.start(); } catch (err) { return warn(String(err)); }
  recording = true; startedAt = Date.now();
  els.mic.classList.add('on'); els.mic.setAttribute('aria-pressed', 'true'); els.mic.title = 'Stop and save';
  els.lang.disabled = true;
  setStatus('Listening… press again to stop and save');
  tick = setInterval(() => {
    const s = Math.floor((Date.now() - startedAt) / 1000);
    els.timer.textContent = `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
  }, 250);
}

async function stop(save = true) {
  recording = false;
  clearInterval(tick);
  els.mic.classList.remove('on'); els.mic.setAttribute('aria-pressed', 'false'); els.mic.title = 'Start recording';
  els.lang.disabled = false;
  if (rec) {
    // Wait for the last result to arrive before saving.
    await new Promise((done) => { rec.onend = done; try { rec.stop(); } catch { done(); } setTimeout(done, 1500); });
    rec = null;
  }
  const leftover = els.interim.textContent.trim();
  if (leftover) finalText = (finalText + ' ' + leftover).trim();
  render();
  if (!save) return setStatus('Stopped');
  if (!finalText) return setStatus('Nothing was heard, so nothing was saved');
  setStatus('Saving…');
  try {
    await api('transcripts', {
      method: 'POST',
      body: JSON.stringify({ text: finalText, language: els.lang.value, duration_ms: Date.now() - startedAt }),
    });
    setStatus('Saved. Press the mic to record again');
    loadHistory();
  } catch (err) { warn('Could not save: ' + err.message); setStatus('Not saved'); }
}

els.mic.addEventListener('click', () => (recording ? stop() : start()));

// ---------- history (CRUD) ----------
const fmtDate = (iso) => new Date(iso).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' });
const fmtDur = (ms) => { const s = Math.round(ms / 1000); return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`; };
let items = [], editing = null;

async function loadHistory() {
  const q = els.search.value.trim();
  try { items = await api('transcripts' + (q ? '?q=' + encodeURIComponent(q) : '')); }
  catch (err) { return warn('Could not load history: ' + err.message); }
  els.list.replaceChildren(...items.map(itemView));
  els.empty.hidden = items.length > 0;
  els.empty.textContent = q ? 'No transcripts match your search.' : 'No transcripts yet. Record one above.';
}

function button(label, onClick, cls = '') {
  const b = document.createElement('button'); b.textContent = label; b.className = cls; b.onclick = onClick; return b;
}

function itemView(t) {
  const li = document.createElement('li');
  const head = document.createElement('div'); head.className = 'item-head';
  const title = document.createElement('strong'); title.textContent = t.title;
  const meta = document.createElement('span'); meta.className = 'item-meta';
  meta.textContent = `${fmtDate(t.created_at)} · ${fmtDur(t.duration_ms)} · ${t.language}` + (t.updated_at !== t.created_at ? ' · edited' : '');
  head.append(title, meta);
  const text = document.createElement('p'); text.textContent = t.text;
  const actions = document.createElement('div'); actions.className = 'actions';
  actions.append(
    button('Play', () => speak(t)),
    button('Copy', (e) => navigator.clipboard.writeText(t.text).then(() => { e.target.textContent = 'Copied'; setTimeout(() => (e.target.textContent = 'Copy'), 1200); })),
    button('Edit', () => openEditor(t)),
    button('Delete', () => remove(t), 'danger'),
  );
  li.append(head, text, actions);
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
    await api('transcripts/' + editing.id, {
      method: 'PUT', body: JSON.stringify({ title: els.editTitle.value, text: els.editText.value }),
    });
    loadHistory();
  } catch (err) { warn('Could not update: ' + err.message); }
  editing = null;
});

async function remove(t) {
  if (!confirm(`Delete "${t.title}"?`)) return;
  try { await api('transcripts/' + t.id, { method: 'DELETE' }); loadHistory(); }
  catch (err) { warn('Could not delete: ' + err.message); }
}

let searchTimer;
els.search.addEventListener('input', () => { clearTimeout(searchTimer); searchTimer = setTimeout(loadHistory, 250); });

if (!Recognition) warn('Live transcription needs Chrome, Edge or Safari. You can still browse and edit saved transcripts.');
loadHistory();
