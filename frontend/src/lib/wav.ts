/**
 * Browser-side audio preparation for voice uploads (D33). The server scores 16-bit PCM WAV; integer PCM WAV
 * is uploaded unchanged (the server converts 8/24/32-bit), anything else the browser can decode (MP3, M4A,
 * OGG, WebM, float WAV) is decoded here and re-encoded as 16-bit PCM WAV (at the browser's audio rate,
 * usually 44.1/48 kHz, up to two channels).
 */

function isIntegerPcmWav(head: DataView): boolean {
  if (head.byteLength < 22) return false;
  const tag = (o: number) => String.fromCharCode(head.getUint8(o), head.getUint8(o + 1), head.getUint8(o + 2), head.getUint8(o + 3));
  if (tag(0) !== "RIFF" || tag(8) !== "WAVE" || tag(12) !== "fmt ") return false;
  return head.getUint16(20, true) === 1; // WAVE_FORMAT_PCM (not float 3, not extensible 0xFFFE)
}

function encodeWav(buf: AudioBuffer): Blob {
  const ch = Math.min(2, buf.numberOfChannels);
  const n = buf.length;
  const data = new DataView(new ArrayBuffer(44 + n * ch * 2));
  const str = (o: number, s: string) => [...s].forEach((c, i) => data.setUint8(o + i, c.charCodeAt(0)));
  str(0, "RIFF");
  data.setUint32(4, 36 + n * ch * 2, true);
  str(8, "WAVE");
  str(12, "fmt ");
  data.setUint32(16, 16, true);
  data.setUint16(20, 1, true);
  data.setUint16(22, ch, true);
  data.setUint32(24, buf.sampleRate, true);
  data.setUint32(28, buf.sampleRate * ch * 2, true);
  data.setUint16(32, ch * 2, true);
  data.setUint16(34, 16, true);
  str(36, "data");
  data.setUint32(40, n * ch * 2, true);
  const chans = Array.from({ length: ch }, (_, i) => buf.getChannelData(i));
  let o = 44;
  for (let i = 0; i < n; i++) {
    for (let c = 0; c < ch; c++) {
      const s = Math.max(-1, Math.min(1, chans[c][i]));
      data.setInt16(o, s < 0 ? s * 0x8000 : s * 0x7fff, true);
      o += 2;
    }
  }
  return new Blob([data.buffer], { type: "audio/wav" });
}

export type PreparedAudio = { blob: Blob; converted: boolean; duration: number | null };

/** Returns a WAV the server accepts, or throws a readable error. */
export async function prepareAudio(file: File): Promise<PreparedAudio> {
  const bytes = await file.arrayBuffer();
  if (isIntegerPcmWav(new DataView(bytes, 0, Math.min(64, bytes.byteLength)))) return { blob: file, converted: false, duration: null };
  const ctx = new AudioContext();
  try {
    const decoded = await ctx.decodeAudioData(bytes.slice(0));
    return { blob: encodeWav(decoded), converted: true, duration: decoded.duration };
  } catch {
    throw new Error(`${file.name}: this browser can't decode it. Convert it to WAV first.`);
  } finally {
    void ctx.close();
  }
}

/** Output name for an uploaded file: always .wav, unique per upload. */
export const wavName = (prefix: string, original: string) =>
  `${prefix}_${original.replace(/\.[^.]+$/, "").replace(/[^A-Za-z0-9_-]+/g, "-").slice(0, 60) || "audio"}.wav`;
