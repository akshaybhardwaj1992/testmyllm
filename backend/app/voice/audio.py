"""Audio intake for voice testing (D33): WAV validation/normalization, safe ZIP reading, a sample pack.

DeepEval's voice metrics decode 16-bit PCM WAV only, so every clip is stored as 16-bit PCM WAV:
8/24/32-bit integer PCM is converted on upload; compressed formats (MP3, M4A, ...) are converted to WAV
in the browser before upload (the UI does this), or rejected here with a clear message.
"""
from __future__ import annotations

import hashlib
import io
import json
import math
import random
import wave
import zipfile
from dataclasses import dataclass
from pathlib import PurePosixPath

MAX_CLIP_BYTES = 25 * 1024 * 1024
MAX_UPLOAD_BYTES = 200 * 1024 * 1024
MAX_CLIP_SECONDS = 600
MAX_FILES = 2000
MANIFEST_NAMES = ("manifest.json", "calls.json")


class AudioError(ValueError):
    """A user-facing problem with an uploaded file."""


@dataclass
class Clip:
    filename: str
    data: bytes  # 16-bit PCM WAV
    sha256: str
    duration_s: float
    sample_rate: int
    channels: int


def _to_int16(frames: bytes, width: int) -> bytes:
    import numpy as np

    if width == 2:
        return frames
    if width == 1:  # 8-bit WAV is unsigned
        a = (np.frombuffer(frames, dtype=np.uint8).astype(np.int16) - 128) << 8
        return a.astype("<i2").tobytes()
    if width == 3:
        b = np.frombuffer(frames, dtype=np.uint8).reshape(-1, 3)
        return b[:, 1:].copy().tobytes()  # little-endian: keep the 2 most significant bytes
    if width == 4:
        return (np.frombuffer(frames, dtype="<i4") >> 16).astype("<i2").tobytes()
    raise AudioError(f"unsupported sample width {width * 8}-bit")


def normalize_wav(data: bytes, filename: str) -> Clip:
    if len(data) > MAX_CLIP_BYTES:
        raise AudioError(f"{filename}: larger than {MAX_CLIP_BYTES // (1024 * 1024)} MB")
    if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        hint = " (MP3/M4A/OGG: upload it from the Voice Testing page, which converts it to WAV, or convert it first)"
        raise AudioError(f"{filename}: not a WAV file{hint}")
    try:
        with wave.open(io.BytesIO(data), "rb") as w:
            ch, width, sr, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
            frames = w.readframes(n)
    except (wave.Error, EOFError) as e:
        raise AudioError(f"{filename}: unreadable WAV ({e}); use PCM (not float or compressed) WAV") from e
    if ch not in (1, 2):
        raise AudioError(f"{filename}: {ch} channels; use mono or stereo")
    if not 8000 <= sr <= 96000:
        raise AudioError(f"{filename}: sample rate {sr} Hz is outside 8–96 kHz")
    if n == 0:
        raise AudioError(f"{filename}: the file has no audio")
    duration = n / sr
    if duration > MAX_CLIP_SECONDS:
        raise AudioError(f"{filename}: {duration:.0f}s is longer than {MAX_CLIP_SECONDS // 60} minutes (one clip per turn)")
    pcm = _to_int16(frames, width)
    if width != 2:
        out = io.BytesIO()
        with wave.open(out, "wb") as w:
            w.setnchannels(ch)
            w.setsampwidth(2)
            w.setframerate(sr)
            w.writeframes(pcm)
        data = out.getvalue()
    return Clip(filename=filename, data=data, sha256=hashlib.sha256(data).hexdigest(), duration_s=round(duration, 3),
                sample_rate=sr, channels=ch)


def read_archive(raw: bytes) -> tuple[dict, dict[str, bytes]]:
    """ZIP with manifest.json + audio files. Returns (manifest, {basename: bytes}). Zip-bomb and path safe."""
    if len(raw) > MAX_UPLOAD_BYTES:
        raise AudioError(f"The archive is larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
    try:
        z = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile as e:
        raise AudioError("Not a valid ZIP file") from e
    infos = [i for i in z.infolist() if not i.is_dir() and not PurePosixPath(i.filename).name.startswith((".", "__MACOSX"))
             and "__MACOSX" not in i.filename]
    if len(infos) > MAX_FILES:
        raise AudioError(f"The archive has more than {MAX_FILES} files")
    if sum(i.file_size for i in infos) > MAX_UPLOAD_BYTES:
        raise AudioError(f"The archive expands to more than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
    manifest = None
    files: dict[str, bytes] = {}
    for i in infos:
        name = PurePosixPath(i.filename.replace("\\", "/")).name
        if i.file_size > MAX_CLIP_BYTES and name.lower() not in MANIFEST_NAMES:
            raise AudioError(f"{name}: larger than {MAX_CLIP_BYTES // (1024 * 1024)} MB")
        data = z.read(i)
        if name.lower() in MANIFEST_NAMES:
            if manifest is not None:
                raise AudioError("The archive has more than one manifest.json")
            try:
                manifest = json.loads(data.decode("utf-8-sig"))
            except (UnicodeDecodeError, json.JSONDecodeError) as e:
                raise AudioError(f"manifest.json is not valid JSON: {e}") from e
        else:
            if name in files:
                raise AudioError(f"Two files are named {name}; file names must be unique in the archive")
            files[name] = data
    if manifest is None:
        raise AudioError("The archive has no manifest.json (see the sample pack for the format)")
    return manifest, files


# ------------------------------------------------------------------ sample pack (synthetic, speech-like tones)
def _synth(seconds: float, f0: float, *, sr: int = 16000, amp: float = 0.3, noise: float = 0.01,
           gap_mid: float = 0.0, flat: bool = False, seed: int = 0) -> bytes:
    rnd = random.Random(seed)
    out = bytearray()
    ph = 0.0
    n = int(seconds * sr)
    for i in range(n):
        t = i / sr
        env = 1.0 if flat else 0.5 * (1 - math.cos(2 * math.pi * 4 * t))
        if gap_mid and abs(t - seconds / 2) < gap_mid / 2:
            env = 0.0
        f = f0 * (1 + (0 if flat else 0.08 * math.sin(2 * math.pi * 0.7 * t)))
        ph += 2 * math.pi * f / sr
        s = amp * env * (math.sin(ph) + 0.4 * math.sin(2 * ph) + 0.2 * math.sin(3 * ph)) / 1.6 + rnd.gauss(0, noise)
        out += int(max(-1.0, min(1.0, s)) * 32767).to_bytes(2, "little", signed=True)
    b = io.BytesIO()
    with wave.open(b, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(bytes(out))
    return b.getvalue()


def sample_pack() -> bytes:
    """A ready-to-upload ZIP: one healthy call and one with a slow, clipped, partly missing agent."""
    files = {
        "good_u1.wav": _synth(1.6, 140, seed=1), "good_a1.wav": _synth(1.5, 205, seed=2),
        "good_u2.wav": _synth(1.0, 138, seed=3), "good_a2.wav": _synth(1.8, 200, seed=4),
        "bad_u1.wav": _synth(1.6, 140, seed=5),
        "bad_a1.wav": _synth(2.2, 200, amp=1.7, noise=0.2, gap_mid=0.9, flat=True, seed=6),
        "bad_u2.wav": _synth(1.0, 140, seed=7),
    }
    manifest = {
        "name": "Sample: restaurant booking calls",
        "description": "Synthetic speech-like audio so you can try Voice Testing. Replace with real call recordings.",
        "calls": [
            {"key": "booking-ok", "name": "Booking, healthy agent",
             "criteria": "The agent confirms the booking with the number of people and the time.",
             "turns": [
                 {"role": "user", "text": "Hi, I'd like to book a table for tonight.", "audio": "good_u1.wav", "start_time": 0.0},
                 {"role": "assistant", "text": "Sure! For how many people, and what time?", "audio": "good_a1.wav", "start_time": 2.2},
                 {"role": "user", "text": "Four people at 7 pm.", "audio": "good_u2.wav", "start_time": 4.3},
                 {"role": "assistant", "text": "Done: a table for four at 7 pm tonight. See you then!", "audio": "good_a2.wav", "start_time": 5.9},
             ]},
            {"key": "booking-broken", "name": "Booking, slow and glitchy agent",
             "criteria": "The agent confirms the booking with the number of people and the time.",
             "turns": [
                 {"role": "user", "text": "Hi, I'd like to book a table for tonight.", "audio": "bad_u1.wav", "start_time": 0.0},
                 {"role": "assistant", "text": "Sure, for how many?", "audio": "bad_a1.wav", "start_time": 6.8},
                 {"role": "user", "text": "Four people at 7 pm.", "audio": "bad_u2.wav", "start_time": 9.6},
                 {"role": "assistant", "text": "", "audio": None},
             ]},
        ],
    }
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(manifest, indent=2))
        for name, data in files.items():
            z.writestr(name, data)
    return out.getvalue()
