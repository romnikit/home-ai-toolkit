#!/usr/bin/env python3

import math
import time
import gc
import json

from dataclasses import asdict, is_dataclass
import mlx.core as mx
import os
from collections import deque
from pathlib import Path
from mlx_audio.stt import load

#TRANSCRIBING_MODEL = "mlx-community/whisper-large-v3-turbo-asr-fp16"
#TRANSCRIBING_MODEL = "mlx-community/whisper-large-v3-asr-fp16"

# https://huggingface.co/flo5k5/Voxtral-Mini-4B-Realtime-2602-MLX-6bit
TRANSCRIBING_MODEL = "flo5k5/Voxtral-Mini-4B-Realtime-2602-MLX-6bit"

# https://huggingface.co/flo5k5/Voxtral-Mini-4B-Realtime-2602-MLX-8bit
#TRANSCRIBING_MODEL = "flo5k5/Voxtral-Mini-4B-Realtime-2602-MLX-8bit"

# https://huggingface.co/mlx-community/Voxtral-Mini-4B-Realtime-2602-fp16
#TRANSCRIBING_MODEL = "mlx-community/Voxtral-Mini-4B-Realtime-2602-fp16"

# List of the extensions to include (only known to be supported media types).
INCLUDE = {
    "mp3", "ogg", "wav", "m4a", "m4b", "aac",
    "mkv", "m4v", "ts", "mp4", "mov", "flv", "avi", "wmv", "webm",
}

# List of the extensions that are not to be processed 100%.
EXCLUDE = {
    "pdf", "json", "txt", "sh", "doc", "docx", "xlsx", "lnk", "ds_store", "css", "html",
    "js", "png", "jpg", "jpeg", "jfif", "bmp", "epub", "fb2", "fb3", "zip", "db",
    "без названия", "prc", "tgs", "url", "image", "webp", "mhtml", "rar",
}

# Choose your marker. Your current script uses .json as "already processed".
MARKER_EXT = ".json"

# Can be defined as "en","nl","ru" and many others (see 'mlx_whisper' output).
LANGUAGE = "ru"

# Load once at module level (or inside a class / @functools.lru_cache)
_MODEL = None

def get_model():
    global _MODEL
    if _MODEL is None:
        _MODEL = load(TRANSCRIBING_MODEL, strict=True)
    return _MODEL

def should_consider(path: Path) -> bool:
    name = path.name
    if "." not in name:
        return False
    ext = name.rsplit(".", 1)[1].lower()
    if ext in EXCLUDE:
        return False
    return ext in INCLUDE

def already_processed(path: Path) -> bool:
    return (path.with_suffix(MARKER_EXT)).exists()

def _validate_model(model):
    required = ("_load_audio", "_encode_and_prefill", "_next_token_mx")
    decoder = getattr(model, "decoder", None)
    if not all(callable(getattr(model, name, None)) for name in required):
        raise RuntimeError("This helper requires mlx-audio's Voxtral Realtime file-decoder API.")
    if not all(callable(getattr(decoder, name, None)) for name in
               ("tok_embeddings", "forward", "logits")):
        raise RuntimeError("Unsupported Voxtral decoder API; keep using model.generate().")


def _load_mono(model, audio):
    if isinstance(audio, (str, Path)):
        from mlx_audio.stt.utils import load_audio

        audio = load_audio(str(audio), sr=16000)
    if getattr(audio, "ndim", 1) != 1:
        raise ValueError("Array input must be mono, 16 kHz, and one-dimensional.")
    return model._load_audio(audio)


def generate_pipelined(
    model,
    audio,
    *,
    max_tokens=None,
    temperature=0.0,
    transcription_delay_ms=2400,
    verbose=False,
    ):

    """Return the same STTOutput dataclass as Voxtral's file generate().

    A path is downmixed/resampled to mono 16 kHz. Arrays must already be
    mono 16 kHz. max_tokens=None chooses a budget from audio duration.
    Use temperature=0.0 for the controlled baseline/pipeline comparison.
    Encoding and token-budget behavior otherwise follow the native file loop.
    Do not call concurrently on the same model instance.
    """
    import mlx.core as mx
    from mlx_audio.stt.models.base import STTOutput

    _validate_model(model)
    if not isinstance(temperature, (int, float)) or temperature < 0:
        raise ValueError("temperature must be one nonnegative number, e.g. 0.0.")
    audio_np = _load_mono(model, audio)
    if not len(audio_np):
        raise ValueError("Audio is empty.")
    if max_tokens is None:
        max_tokens = math.ceil(len(audio_np) / 1280) + 256
    if not isinstance(max_tokens, int) or isinstance(max_tokens, bool) or max_tokens < 1:
        raise ValueError("max_tokens must be a positive integer or None.")

    state = model._encode_and_prefill(
        audio_np, verbose=verbose, transcription_delay_ms=transcription_delay_ms
    )
    if not isinstance(state, tuple) or len(state) != 7:
        raise RuntimeError("Voxtral's private prefill API changed; use model.generate().")
    adapter, n_audio, prompt_len, logits, cache, encoder_chunks, started = state
    adapter_len = adapter.shape[0]
    generated = []
    pending = model._next_token_mx(logits, temperature)
    mx.async_eval(pending)
    decode_started = time.time()

    for pos in range(prompt_len, n_audio):
        # Retain exactly the existing on-demand audio encoder schedule.
        if encoder_chunks is not None and pos >= adapter_len:
            try:
                chunk = next(encoder_chunks)
                projected = model.encoder.downsample_and_project(chunk)
                mx.eval(projected)
                adapter = mx.concatenate([adapter, projected], axis=0)
                adapter_len = adapter.shape[0]
            except StopIteration:
                encoder_chunks = None

        previous = pending
        # GPU tensor -> embedding lookup, without a Python-int round trip.
        token_embed = model.decoder.tok_embeddings(previous.reshape(1))[0]
        embed = adapter[pos] + token_embed if pos < adapter_len else token_embed
        h, cache = model.decoder.forward(embed[None, :], start_pos=pos, cache=cache)
        logits = model.decoder.logits(h.squeeze(0))
        pending = model._next_token_mx(logits, temperature)
        mx.async_eval(pending)

        # Only now synchronize the PREVIOUS token with the host.
        token = int(previous.item())
        generated.append(token)
        if token == model.config.eos_token_id or len(generated) > max_tokens:
            break
        if len(generated) % 256 == 0:
            mx.clear_cache()
    else:
        # Match the native file decoder's final pending-token handling.
        generated.append(int(pending.item()))

    # An EOS/limit stop can leave one extra queued step. Drain it so timings
    # include all submitted GPU work and the next file starts without leftovers.
    mx.eval(pending)
    if generated and generated[-1] == model.config.eos_token_id:
        generated.pop()
    text = model._tokenizer.decode(generated).strip()
    ended = time.time()
    total_time = ended - started
    decode_time = ended - decode_started
    if verbose:
        n = len(generated)
        print(f"Pipelined decode: {n} tokens in {decode_time:.3f}s "
              f"({n / decode_time:.1f} tok/s, "
              f"{decode_time / max(n, 1) * 1000:.1f} ms/tok)")
        print(f"Total: {total_time:.3f}s")
    mx.clear_cache()
    return STTOutput(
        text=text,
        prompt_tokens=prompt_len,
        generation_tokens=len(generated),
        total_tokens=prompt_len + len(generated),
        total_time=total_time,
        prompt_tps=prompt_len / total_time if total_time > 0 else 0,
        generation_tps=len(generated) / decode_time if decode_time > 0 else 0,
    )

def process_media(path: Path) -> None:
    out = path.with_suffix(".json")
    try:
        model = get_model()

        params = dict(
            temperature=0.0,
            transcription_delay_ms=2400,
            max_tokens=None,
            verbose=True,
        )

        audio = model._load_audio(str(path))
        result = generate_pipelined(
            model,
            audio,
            **params,
        )

        # Convert STTOutput object to a JSON-serializable dict
        if is_dataclass(result):
            payload = asdict(result)
        elif hasattr(result, "__dict__"):
            payload = vars(result)
        else:
            payload = result

        with open(out, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)

    except Exception as e:
        print(f"ERROR transcribing {path.name}: {e}")

    finally:
        # Clears temporary activation buffers ONLY; keeps _MODEL weights in RAM
        mx.clear_cache()
        gc.collect()


def walk(root: Path):
    """Fast scandir-based recursion, yields file Paths."""
    stack = [root]
    queue = deque([root])
    while queue:
        d = queue.popleft()
        try:
            with os.scandir(d) as it:
                entries = sorted(it, key=lambda e: e.name, reverse=False)

            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    queue.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False):
                    yield Path(entry.path)

        except (PermissionError, FileNotFoundError):
            continue

def process_tree(root: str) -> None:
    seen = 0
    for file_path in walk(Path(root)):
        seen += 1
        if seen % 1000 == 0:
            print(f"Scanned {seen} files...", end="\r")

        if not should_consider(file_path):
            continue
        if already_processed(file_path):
            continue

        print(f"Processing '{file_path}' media...")
        process_media(file_path)
        print()  # end the \r line

def main(argv: list[str]) -> int:
    if not argv:
        argv = ["."]
    for item in argv:
        print(f"PROCESSING: {item}")
        process_tree(item)
    return 0

if __name__ == "__main__":
    import sys
    roots = sys.argv[1:] or ["."]
    main(roots)
