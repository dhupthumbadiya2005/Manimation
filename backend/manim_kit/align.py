"""Word timings for narration lines: *when* each word of a line is spoken.

Scenes use them through ``self.wait_until_word("tangent line")`` so an
animation starts on the word that names it (see ``base_scene``), and the
evaluation uses them to measure audio/visual sync (``app.pipeline.sync_metrics``).

Three ways to get timings, from cheapest to most accurate:

- ``estimate``: no audio needed. The line's duration is split over its words in
  proportion to syllables, with pauses at punctuation. Used for silent previews.
- ``energy``: decodes the audio (ffmpeg) and finds where speech starts, ends and
  pauses from the signal energy, then spreads words over the speech between
  pauses. No model, no download.
- ``whisper``: forced alignment with faster-whisper word timestamps (optional
  dependency, ``uv sync --extra align``), matched back to the script words, so
  recognition mistakes do not matter. Most accurate.

``auto`` picks ``whisper`` when installed, else ``energy``. Results are cached
next to the audio file. Everything here is pure Python + ffmpeg.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

WORD = re.compile(r"[A-Za-z0-9]+(?:['’][A-Za-z]+)?")
VOWEL_GROUPS = re.compile(r"[aeiouy]+")
# Pause (seconds) a speaker makes after these marks.
PUNCT_PAUSE = {",": 0.18, ";": 0.25, ":": 0.25, ".": 0.35, "!": 0.35, "?": 0.35, "—": 0.2, "-": 0.0}
LEAD_IN = 0.05     # TTS audio starts with a short silence
TAIL = 0.15
SAMPLE_RATE = 16000
FRAME_S = 0.01     # energy frame
MIN_PAUSE_S = 0.12

METHODS = ("estimate", "energy", "whisper")


@dataclass
class WordTime:
    word: str          # normalized (lowercase) script word
    start: float       # seconds from the start of the line's audio
    end: float


# ---- text ----------------------------------------------------------------------

def tokenize(text: str) -> list[tuple[str, int, int]]:
    """Script words as (normalized word, char start, char end)."""
    return [(m.group().lower().replace("’", "'"), m.start(), m.end()) for m in WORD.finditer(text)]


def find_phrase(words: list[tuple[str, int, int]] | list[str], phrase: str, start: int = 0) -> int | None:
    """Index of the first word of ``phrase`` in ``words`` at or after ``start``."""
    seq = [w[0] if isinstance(w, tuple) else w for w in words]
    target = [w for w, *_ in tokenize(phrase)]
    if not target:
        return None
    for i in range(start, len(seq) - len(target) + 1):
        if seq[i:i + len(target)] == target:
            return i
    return None


def syllables(word: str) -> int:
    if word.isdigit():
        return max(1, len(word))       # "1024" is said as several words
    groups = VOWEL_GROUPS.findall(word.lower())
    n = len(groups)
    if word.lower().endswith("e") and n > 1 and not word.lower().endswith(("le", "ee")):
        n -= 1
    return max(1, n)


def _pause_after(text: str, end: int) -> float:
    rest = text[end:end + 3].strip()
    return PUNCT_PAUSE.get(rest[:1], 0.0) if rest else 0.0


# ---- estimate --------------------------------------------------------------------

def estimate(text: str, duration: float, speech_start: float | None = None,
             speech_end: float | None = None) -> list[WordTime]:
    """Spread the words over [speech_start, speech_end] by syllables, with pauses."""
    words = tokenize(text)
    if not words:
        return []
    s0 = LEAD_IN if speech_start is None else speech_start
    s1 = max(s0 + 0.1, (duration - TAIL) if speech_end is None else speech_end)
    pauses = [_pause_after(text, end) for _, _, end in words[:-1]] + [0.0]
    weights = [syllables(w) for w, *_ in words]
    total_pause = min(sum(pauses), 0.35 * (s1 - s0))
    scale_pause = total_pause / sum(pauses) if sum(pauses) else 0.0
    per_syl = (s1 - s0 - total_pause) / sum(weights)
    out, t = [], s0
    for (w, *_), wt, p in zip(words, weights, pauses):
        end = t + wt * per_syl
        out.append(WordTime(w, round(t, 3), round(end, 3)))
        t = end + p * scale_pause
    return out


# ---- energy ----------------------------------------------------------------------

def decode(audio: Path) -> "list[float]":
    """Mono 16 kHz samples in [-1, 1] via ffmpeg (handles wav and mp3)."""
    import numpy as np

    proc = subprocess.run(["ffmpeg", "-v", "error", "-i", str(audio), "-f", "s16le", "-ac", "1",
                           "-ar", str(SAMPLE_RATE), "-"], capture_output=True, check=True)
    return np.frombuffer(proc.stdout, dtype=np.int16).astype(np.float32) / 32768.0


def speech_segments(samples, min_pause: float = MIN_PAUSE_S) -> list[tuple[float, float]]:
    """(start, end) seconds of speech, split at pauses of at least ``min_pause``."""
    import numpy as np

    n = int(SAMPLE_RATE * FRAME_S)
    frames = len(samples) // n
    if frames == 0:
        return []
    rms = np.sqrt((samples[:frames * n].reshape(frames, n) ** 2).mean(axis=1) + 1e-12)
    db = 20 * np.log10(rms)
    threshold = max(db.max() - 35.0, np.percentile(db, 20) + 6.0)
    voiced = db > threshold
    segments, start, silent_run = [], None, 0
    for i, v in enumerate(voiced):
        if v:
            if start is None:
                start = i
            silent_run = 0
        elif start is not None:
            silent_run += 1
            if silent_run * FRAME_S >= min_pause:
                segments.append((start * FRAME_S, (i - silent_run + 1) * FRAME_S))
                start, silent_run = None, 0
    if start is not None:
        segments.append((start * FRAME_S, (frames - silent_run) * FRAME_S))
    return [(round(a, 3), round(b, 3)) for a, b in segments if b - a >= 0.05]


def energy(audio: Path, text: str) -> list[WordTime]:
    samples = decode(audio)
    duration = len(samples) / SAMPLE_RATE
    segs = speech_segments(samples)
    if not segs:
        return estimate(text, duration)
    words = tokenize(text)
    # Phrases = word runs ending at punctuation. If the audio has exactly as many
    # pauses as the text has phrase breaks, map phrase i -> segment i; otherwise
    # spread over the whole speech span.
    breaks = [i for i, (_, _, end) in enumerate(words[:-1]) if _pause_after(text, end) > 0]
    if len(segs) == len(breaks) + 1:
        out, lo = [], 0
        for seg, hi in zip(segs, breaks + [len(words) - 1]):
            chunk = text[words[lo][1]:words[hi][2]]
            out.extend(estimate(chunk, duration, seg[0], seg[1]))
            lo = hi + 1
        return out
    return estimate(text, duration, segs[0][0], segs[-1][1])


# ---- whisper -----------------------------------------------------------------------

_MODELS: dict = {}


def whisper_available() -> bool:
    try:
        import faster_whisper  # noqa: F401
        return True
    except ImportError:
        return False


def _model(name: str):
    if name not in _MODELS:
        import logging
        logging.getLogger("faster_whisper").setLevel(logging.WARNING)
        from faster_whisper import WhisperModel
        _MODELS[name] = WhisperModel(name, device="cpu", compute_type="int8")
    return _MODELS[name]


def match_words(script: list[str], heard: list[tuple[str, float, float]], duration: float) -> list[WordTime]:
    """Give every script word a time: copy it from the recognized word it lines
    up with, and interpolate the ones the recognizer missed or misheard."""
    norm = [re.sub(r"[^a-z0-9']", "", w.lower()) for w, *_ in heard]
    times: list[tuple[float, float] | None] = [None] * len(script)
    sm = difflib.SequenceMatcher(a=script, b=norm, autojunk=False)
    for tag, a0, a1, b0, b1 in sm.get_opcodes():
        if tag == "equal" or (tag == "replace" and a1 - a0 == b1 - b0):
            for k in range(a1 - a0):
                times[a0 + k] = (heard[b0 + k][1], heard[b0 + k][2])
    known = [i for i, t in enumerate(times) if t]
    if not known:
        return []
    out = []
    for i, w in enumerate(script):
        if times[i]:
            s, e = times[i]
        else:
            prev = max((k for k in known if k < i), default=None)
            nxt = min((k for k in known if k > i), default=None)
            lo = times[prev][1] if prev is not None else 0.0
            hi = times[nxt][0] if nxt is not None else duration
            span_from = prev if prev is not None else -1
            span_to = nxt if nxt is not None else len(script)
            gap = (hi - lo) / (span_to - span_from - 1)
            s = lo + gap * (i - span_from - 1)
            e = s + gap
        out.append(WordTime(w, round(s, 3), round(e, 3)))
    return out


def whisper(audio: Path, text: str, model: str | None = None) -> list[WordTime]:
    model = model or os.environ.get("MANIMATION_ALIGN_MODEL", "base.en")
    # Decode with ffmpeg ourselves (faster-whisper's own decoder depends on the
    # installed PyAV version); it accepts 16 kHz mono samples directly.
    samples = decode(audio)
    segments, _ = _model(model).transcribe(samples, word_timestamps=True, beam_size=1,
                                           language="en", initial_prompt=text)
    heard = [(w.word.strip(), w.start, w.end) for seg in segments for w in (seg.words or [])]
    script = [w for w, *_ in tokenize(text)]
    return match_words(script, heard, len(samples) / SAMPLE_RATE) or energy(audio, text)


# ---- entry point -------------------------------------------------------------------

def resolve_method(method: str | None = None) -> str:
    method = method or os.environ.get("MANIMATION_ALIGN", "auto")
    if method == "auto":
        return "whisper" if whisper_available() else "energy"
    if method not in METHODS:
        raise ValueError(f"Unknown alignment method {method!r}; expected auto or one of {METHODS}")
    return method


def align(audio: Path | None, text: str, duration: float, method: str | None = None,
          model: str | None = None) -> tuple[list[WordTime], str]:
    """Word timings for one line, and the method actually used. Cached per audio file.
    ``model`` overrides the Whisper model (the evaluation uses a larger one as reference)."""
    method = resolve_method(method)
    if audio is None or method == "estimate":
        return estimate(text, duration), "estimate"
    audio = Path(audio)
    model = (model or os.environ.get("MANIMATION_ALIGN_MODEL", "base.en")) if method == "whisper" else ""
    cache = audio.with_name(f"{audio.name}.{method}{'-' + model if model else ''}.align.json")
    if cache.exists():
        data = json.loads(cache.read_text())
        if data.get("text") == text:
            return [WordTime(**w) for w in data["words"]], method
    words = whisper(audio, text, model) if method == "whisper" else energy(audio, text)
    try:
        cache.write_text(json.dumps({"text": text, "words": [asdict(w) for w in words]}))
    except OSError:
        pass
    return words, method
