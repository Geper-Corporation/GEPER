"""Pieces both speech services share. Standard library only, so they can be tested anywhere."""
import array
import io
import re
import wave

LANGUAGES = ("en", "hi")
MAX_AUDIO_BYTES = 4 * 1024 * 1024
MAX_TEXT_CHARS = 2000

# Words a genetics team says that general speech models often mishear.
GENETICS_PROMPT = (
    "GEPER, SOMA, ClinVar, VCF, ACMG, BRCA1, BRCA2, TP53, CFTR, MRN, variant, heterozygous, "
    "homozygous, pathogenic, likely pathogenic, VUS, exome, genome, chromosome."
)

_SENTENCE_END = re.compile(r"(?<=[.!?।])\s+")


def is_wav(data):
    return len(data) > 44 and data[:4] == b"RIFF" and data[8:12] == b"WAVE"


def sentences(text, longest=300):
    """Split text into pieces short enough for a voice model, at sentence ends where possible."""
    pieces = []
    for sentence in _SENTENCE_END.split((text or "").strip()):
        sentence = sentence.strip()
        while len(sentence) > longest:
            cut = sentence.rfind(",", 0, longest)
            cut = cut if cut > longest // 3 else sentence.rfind(" ", 0, longest)
            cut = cut if cut > 0 else longest
            pieces.append(sentence[:cut + 1].strip())
            sentence = sentence[cut + 1:].strip()
        if sentence:
            pieces.append(sentence)
    return pieces


def wav_bytes(samples, rate, pause_seconds=0.0):
    """Floats in -1..1 (any iterable) to 16-bit mono WAV bytes."""
    pcm = array.array("h", (int(max(-1.0, min(1.0, float(s))) * 32767) for s in samples))
    pcm.extend([0] * int(rate * pause_seconds))
    out = io.BytesIO()
    with wave.open(out, "wb") as file:
        file.setnchannels(1)
        file.setsampwidth(2)
        file.setframerate(rate)
        file.writeframes(pcm.tobytes())
    return out.getvalue()


def join_wavs(parts):
    """Several WAV files with the same format, one after another."""
    if not parts:
        raise ValueError("Nothing to join.")
    frames, params = [], None
    for part in parts:
        with wave.open(io.BytesIO(part), "rb") as file:
            params = params or file.getparams()
            frames.append(file.readframes(file.getnframes()))
    out = io.BytesIO()
    with wave.open(out, "wb") as file:
        file.setparams(params)
        for chunk in frames:
            file.writeframes(chunk)
    return out.getvalue()
