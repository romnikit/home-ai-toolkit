#!/usr/bin/env python3

import math
import time
import gc
import json
import os
import sys
import subprocess
import numpy as np

from collections import deque
from pathlib import Path

import mlx.core as mx
from mlx_audio.stt import load


#TRANSCRIBING_MODEL = "mlx-community/whisper-large-v3-turbo-asr-fp16"
#TRANSCRIBING_MODEL = "mlx-community/whisper-large-v3-asr-fp16"

# https://huggingface.co/mlx-community/Voxtral-Mini-4B-Realtime-2602-4bit
#TRANSCRIBING_MODEL = "mlx-community/Voxtral-Mini-4B-Realtime-2602-4bit"

# https://huggingface.co/flo5k5/Voxtral-Mini-4B-Realtime-2602-MLX-6bit
TRANSCRIBING_MODEL = "flo5k5/Voxtral-Mini-4B-Realtime-2602-MLX-6bit"

# https://huggingface.co/flo5k5/Voxtral-Mini-4B-Realtime-2602-MLX-8bit
#TRANSCRIBING_MODEL = "flo5k5/Voxtral-Mini-4B-Realtime-2602-MLX-8bit"

# https://huggingface.co/mlx-community/Voxtral-Mini-4B-Realtime-2602-fp16
#TRANSCRIBING_MODEL = "mlx-community/Voxtral-Mini-4B-Realtime-2602-fp16"

JSON_TEMPLATE = {
    "text": "",
    "engine_version": "2026-12-18",
    "model_url": "https://huggingface.co/flo5k5/Voxtral-Mini-4B-Realtime-2602-MLX-6bit",
}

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
# LANGUAGE = "ru"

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


DEFAULT_SAMPLE_RATE = 16000
DEFAULT_CHUNK_MS = 10000 # 2400

def stream_audio_file(file_path: str, sample_rate: int = DEFAULT_SAMPLE_RATE, chunk_ms: int = DEFAULT_CHUNK_MS):

    """Decodes any audio/video file via ffmpeg into mono float32 PCM chunks."""
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-loglevel", "error",
        "-i", file_path,
        "-f", "f32le",          # 32-bit float little-endian PCM
        "-acodec", "pcm_f32le",
        "-ac", "1",             # Downmix to mono
        "-ar", str(sample_rate),# Resample to 16kHz
        "pipe:1",
    ]

    bytes_per_chunk = int(sample_rate / 1000 * 4 * chunk_ms)
    process = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    try:
        while True:
            # Accumulate until full chunk OR true EOF so float32 boundaries never split
            buf = bytearray()
            while len(buf) < bytes_per_chunk:
                piece = process.stdout.read(bytes_per_chunk - len(buf))
                if not piece:
                    break
                buf.extend(piece)
            if not buf:
                break

            valid_len = len(buf) - (len(buf) % 4)
            if valid_len > 0:
                yield np.frombuffer(buf[:valid_len], dtype=np.float32).copy()
    finally:
        if process.poll() is None:
            process.terminate()
        process.stdout.close()
        stderr_msg = process.stderr.read().decode("utf-8", errors="replace").strip()
        process.stderr.close()
        rc = process.wait()
        if rc not in (0, -15):
            raise RuntimeError(f"ffmpeg failed (exit {rc}): {stderr_msg}")

def process_media(path: Path) -> None:
    out = path.with_suffix(".json")
    try:
        model = get_model()

        # Feed chunks from any media file into the session
        session = model.create_streaming_session(
            transcription_delay_ms=2400, max_tokens=sys.maxsize)

        payload = JSON_TEMPLATE
        # Generous cap so lookahead bursts never fall behind
        max_tokens_per_step = max(256, int(DEFAULT_CHUNK_MS * 32 / 1000))

        #max_tokens_per_step = int(DEFAULT_CHUNK_MS * 16 / 1000 + 1)

        chunk_counter = 0
        for pcm_chunk in stream_audio_file(
                str(path), sample_rate=session.input_sample_rate,
                chunk_ms=DEFAULT_CHUNK_MS):
            chunk_counter += 1

            # In theory session can be closed. For example, because of the long silence.
            # Re-create then - we still need to process samples.
            if session.done:
                print("\n!!! SESSION IS DONE IN LOOP. RECREATE!!!\n")
                session = model.create_streaming_session(transcription_delay_ms=2400)

            session.feed(pcm_chunk)
            deltas = session.step(max_decode_tokens = max_tokens_per_step)
            if deltas:
                s = "".join(deltas)
                print(s, end="", flush=True)
                payload["text"] += s

        # print(f"\n>>> INPUT STREAM IS DEPLETED.")
        session.close()

        # We can still have something in the closed session.
        while not session.done:
            deltas = session.step(max_decode_tokens = max_tokens_per_step)
            if deltas:
                s = "".join(deltas)
                print(s, end="", flush=True)
                payload["text"] += s

        print("\n---------------------------------------")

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
