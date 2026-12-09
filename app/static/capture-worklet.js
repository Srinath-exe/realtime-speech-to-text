// Microphone capture: turns the mic's Float32 samples into 16 kHz mono 16-bit PCM frames of ~100 ms for the
// server, plus a loudness level for the mic ring. The AudioContext is asked for 16 kHz; if the browser runs at
// another rate, the samples are resampled here (linear interpolation, plenty for speech).
const OUT_RATE = 16000;
const FRAME = 1600; // 100 ms at 16 kHz

class Capture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.step = sampleRate / OUT_RATE;
    this.pos = 0;
    this.buf = new Int16Array(FRAME);
    this.n = 0;
    this.sumSq = 0;
    this.count = 0;
  }

  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (!ch) return true;
    for (; this.pos < ch.length; this.pos += this.step) {
      const i = Math.floor(this.pos), f = this.pos - i;
      const s = Math.max(-1, Math.min(1, ch[i] + (ch[i + 1 < ch.length ? i + 1 : i] - ch[i]) * f));
      this.buf[this.n++] = s < 0 ? s * 0x8000 : s * 0x7fff;
      this.sumSq += s * s; this.count++;
      if (this.n === FRAME) {
        this.port.postMessage({ pcm: this.buf.buffer, level: Math.sqrt(this.sumSq / this.count) }, [this.buf.buffer]);
        this.buf = new Int16Array(FRAME); this.n = 0; this.sumSq = 0; this.count = 0;
      }
    }
    this.pos -= ch.length;
    return true;
  }
}

registerProcessor('capture', Capture);
