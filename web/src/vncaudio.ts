// SPDX-License-Identifier: GPL-2.0-only
// Sound of a VM in the browser. QEMU sends the guest's sound card output over VNC with its audio
// extension (pseudo-encoding -259, client / server message 255 sub-type 1). noVNC does not speak it,
// so this opens a second, shared VNC connection through the same console proxy (its own one-time
// ticket), which never asks for screen updates and only receives audio: signed 16-bit little-endian
// stereo PCM at 44.1 kHz, played with Web Audio.
import RFB from "@novnc/novnc/lib/rfb";

const ENC_QEMU_AUDIO = -259;
const RATE = 44100;
const CHANNELS = 2;
const FMT_S16 = 3;
const MAX_LAG = 0.5;      // seconds of sound queued before the queue is dropped (keeps the latency low)
const START_LAG = 0.06;   // seconds between receiving the first data and playing it

export type AudioState = "off" | "connecting" | "on" | "error";

export class VncAudio {
  private ws: WebSocket | null = null;
  private ctx: AudioContext | null = null;
  private gain: GainNode | null = null;
  private buf = new Uint8Array(0);
  private stage: "version" | "security" | "challenge" | "result" | "reason" | "init" | "messages" = "version";
  private playAt = 0;
  private pending: Int16Array[] = [];
  private pendingFrames = 0;
  constructor(private onState: (s: AudioState, message?: string) => void) {}

  /** Must be called from a click (browsers only allow sound after a user gesture). */
  start(url: string, password: string, volume = 1) {
    this.stop();
    this.ctx = new AudioContext({ sampleRate: RATE });
    this.gain = this.ctx.createGain();
    this.gain.gain.value = volume;
    this.gain.connect(this.ctx.destination);
    void this.ctx.resume();
    this.onState("connecting");
    const ws = new WebSocket(url, ["binary"]);
    ws.binaryType = "arraybuffer";
    ws.onmessage = (e) => { this.push(new Uint8Array(e.data as ArrayBuffer)); this.parse(password); };
    ws.onclose = () => { if (this.ws === ws) { this.ws = null; this.onState("off"); } };
    ws.onerror = () => this.onState("error", "The sound connection failed");
    this.ws = ws;
    this.stage = "version";
    this.buf = new Uint8Array(0);
    this.playAt = 0;
  }

  setVolume(v: number) { if (this.gain) this.gain.gain.value = v; }

  stop() {
    const ws = this.ws;
    this.ws = null;
    if (ws) {
      try { if (ws.readyState === WebSocket.OPEN) ws.send(new Uint8Array([255, 1, 0, 1])); } catch { /* closing anyway */ }   // op 1: disable
      ws.close();
    }
    void this.ctx?.close();
    this.ctx = null;
    this.gain = null;
    this.pending = [];
    this.pendingFrames = 0;
  }

  private send(bytes: number[] | Uint8Array) { this.ws?.send(bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes)); }

  private push(b: Uint8Array) {
    const n = new Uint8Array(this.buf.length + b.length);
    n.set(this.buf);
    n.set(b, this.buf.length);
    this.buf = n;
  }

  private fail(msg: string) { this.onState("error", msg); const ws = this.ws; this.ws = null; ws?.close(); }

  /** Consume as many complete protocol items from the buffer as there are. */
  private parse(password: string) {
    for (;;) {
      const b = this.buf;
      const dv = new DataView(b.buffer, b.byteOffset, b.byteLength);
      let used = 0;
      if (this.stage === "version") {
        if (b.length < 12) return;
        this.send(new TextEncoder().encode("RFB 003.008\n"));
        used = 12; this.stage = "security";
      } else if (this.stage === "security") {
        if (b.length < 1) return;
        const n = b[0];
        if (n === 0) { this.stage = "reason"; used = 1; }
        else {
          if (b.length < 1 + n) return;
          const types = Array.from(b.subarray(1, 1 + n));
          const t = types.includes(2) ? 2 : types.includes(1) ? 1 : 0;
          if (!t) return this.fail("The VM console offers no supported authentication");
          this.send([t]);
          used = 1 + n; this.stage = t === 2 ? "challenge" : "result";
        }
      } else if (this.stage === "challenge") {
        if (b.length < 16) return;
        this.send(Uint8Array.from(RFB.genDES(password, Array.from(b.subarray(0, 16)))));
        used = 16; this.stage = "result";
      } else if (this.stage === "result") {
        if (b.length < 4) return;
        if (dv.getUint32(0) !== 0) { used = 4; this.stage = "reason"; }
        else { this.send([1]); used = 4; this.stage = "init"; }     // ClientInit: shared
      } else if (this.stage === "reason") {
        if (b.length < 4) return;
        const len = dv.getUint32(0);
        if (b.length < 4 + len) return;
        return this.fail(new TextDecoder().decode(b.subarray(4, 4 + len)) || "Authentication failed");
      } else if (this.stage === "init") {
        if (b.length < 24) return;
        const len = dv.getUint32(20);
        if (b.length < 24 + len) return;
        used = 24 + len; this.stage = "messages";
        const se = new Uint8Array(8);                       // SetEncodings: only the audio extension
        const sv = new DataView(se.buffer);
        se[0] = 2; sv.setUint16(2, 1); sv.setInt32(4, ENC_QEMU_AUDIO);
        this.send(se);
      } else {
        const type = b[0];
        if (type === undefined) return;
        if (type === 0) {                                   // FramebufferUpdate: the audio ack rectangle(s)
          if (b.length < 4) return;
          const rects = dv.getUint16(2);
          if (b.length < 4 + 12 * rects) return;
          for (let i = 0; i < rects; i++) {
            if (dv.getInt32(4 + 12 * i + 8) !== ENC_QEMU_AUDIO) return this.fail("Unexpected screen data on the sound connection");
          }
          used = 4 + 12 * rects;
          const fmt = new Uint8Array(10);                   // 255/1 op 2: format s16, 2 channels, 44.1 kHz
          const fv = new DataView(fmt.buffer);
          fmt[0] = 255; fmt[1] = 1; fv.setUint16(2, 2); fmt[4] = FMT_S16; fmt[5] = CHANNELS; fv.setUint32(6, RATE);
          this.send(fmt);
          this.send([255, 1, 0, 0]);                        // op 0: enable
          this.onState("on");
        } else if (type === 2) {                            // Bell
          used = 1;
        } else if (type === 3) {                            // ServerCutText
          if (b.length < 8) return;
          const len = dv.getUint32(4) & 0x7fffffff;
          if (b.length < 8 + len) return;
          used = 8 + len;
        } else if (type === 255) {
          if (b.length < 4) return;
          const op = dv.getUint16(2);
          if (b[1] !== 1) return this.fail("Unknown QEMU message on the sound connection");
          if (op === 2) {
            if (b.length < 8) return;
            const len = dv.getUint32(4);
            if (b.length < 8 + len) return;
            this.play(b.slice(8, 8 + len));
            used = 8 + len;
          } else {
            used = 4;                                       // 0 = stream ended, 1 = stream begins
            if (op === 0) this.playAt = 0;
          }
        } else {
          return this.fail(`Unexpected VNC message ${type} on the sound connection`);
        }
      }
      this.buf = this.buf.subarray(used);
    }
  }

  private play(pcm: Uint8Array) {
    const ctx = this.ctx;
    if (!ctx || !this.gain) return;
    const samples = new Int16Array(pcm.buffer, pcm.byteOffset, pcm.byteLength >> 1);
    this.pending.push(samples.slice());
    this.pendingFrames += samples.length / CHANNELS;
    if (this.pendingFrames < 1024) return;                  // batch small chunks (~23 ms) into one buffer
    const frames = this.pendingFrames;
    const ab = ctx.createBuffer(CHANNELS, frames, RATE);
    const ch = [ab.getChannelData(0), ab.getChannelData(1)];
    let f = 0;
    for (const s of this.pending) {
      for (let i = 0; i + 1 < s.length; i += 2, f++) { ch[0][f] = s[i] / 32768; ch[1][f] = s[i + 1] / 32768; }
    }
    this.pending = [];
    this.pendingFrames = 0;
    const now = ctx.currentTime;
    if (this.playAt < now || this.playAt - now > MAX_LAG) this.playAt = now + START_LAG;
    const src = ctx.createBufferSource();
    src.buffer = ab;
    src.connect(this.gain);
    src.start(this.playAt);
    this.playAt += ab.duration;
  }
}
