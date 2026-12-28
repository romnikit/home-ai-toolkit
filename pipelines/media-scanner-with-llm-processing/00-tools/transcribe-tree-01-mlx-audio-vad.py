#!/usr/bin/env python3

import gc
import json
import os
import sys
import subprocess
import numpy as np
import torch

from collections import deque
from pathlib import Path

import mlx.core as mx
import mlx_audio.stt
from silero_vad import load_silero_vad, VADIterator

# Toggle between VAD-chunked generate() (for Whisper/TheWhisper)
# and native streaming session (for Voxtral Realtime).
USE_VAD_CHUNKING = True

TRANSCRIBING_MODEL_URL = "https://huggingface.co/enconvo/thewhisper-large-v3-turbo-8bit-mlx"
TRANSCRIBING_MODEL = "enconvo/thewhisper-large-v3-turbo-8bit-mlx"

#TRANSCRIBING_MODEL_URL = "https://huggingface.co/flo5k5/Voxtral-Mini-4B-Realtime-2602-MLX-6bit"
#TRANSCRIBING_MODEL = "flo5k5/Voxtral-Mini-4B-Realtime-2602-MLX-6bit"

#TRANSCRIBING_MODEL_URL = "https://huggingface.co/mlx-community/Qwen3-ASR-1.7B-4bit"
#TRANSCRIBING_MODEL = "mlx-community/Qwen3-ASR-1.7B-4bit"

#TRANSCRIBING_MODEL = "mlx-community/whisper-large-v3-turbo-asr-fp16"
#TRANSCRIBING_MODEL = "mlx-community/whisper-large-v3-asr-fp16"

# https://huggingface.co/mlx-community/Voxtral-Mini-4B-Realtime-2602-4bit
#TRANSCRIBING_MODEL = "mlx-community/Voxtral-Mini-4B-Realtime-2602-4bit"


# https://huggingface.co/flo5k5/Voxtral-Mini-4B-Realtime-2602-MLX-8bit
#TRANSCRIBING_MODEL = "flo5k5/Voxtral-Mini-4B-Realtime-2602-MLX-8bit"

# https://huggingface.co/mlx-community/Voxtral-Mini-4B-Realtime-2602-fp16
#TRANSCRIBING_MODEL = "mlx-community/Voxtral-Mini-4B-Realtime-2602-fp16"

JSON_TEMPLATE = {
    "text": "",
    "engine_version": "2026-12-28",
    "model_url": TRANSCRIBING_MODEL_URL,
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
LANGUAGE = "ru"

# VAD - related configuration ...
DEFAULT_SAMPLE_RATE = 16000
DEFAULT_CHUNK_MS = 10000          # Used when USE_VAD_CHUNKING = False
VAD_WINDOW_SAMPLES = 512          # Silero VAD requires 512 samples (32ms) at 16kHz
VAD_WINDOW_MS = 32
MAX_UTTERANCE_SEC = 88            # Cap below Whisper's 30s native window

# Load models once.
_TS_MODEL = None
_VAD_MODEL = None

def get_vad_model() -> VADIterator:
    global _VAD_MODEL
    if _VAD_MODEL is None:
        vad_model = load_silero_vad(onnx=True)
        _VAD_MODEL = VADIterator(
            vad_model,
            sampling_rate=DEFAULT_SAMPLE_RATE,
            threshold=0.70,                # Probability of being speech.
            min_silence_duration_ms=600,   # Cut after so many ms of silence.
            speech_pad_ms=200,             # Keep so many ms padding around speech
        )
    return _VAD_MODEL


def get_ts_model():
    global _TS_MODEL
    if _TS_MODEL is None:
        _TS_MODEL = mlx_audio.stt.load(TRANSCRIBING_MODEL, strict=True)
    return _TS_MODEL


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


def stream_audio_file(
        file_path: str,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        chunk_ms: int = DEFAULT_CHUNK_MS):

    """Decodes any audio/video file via ffmpeg into mono float32 PCM chunks."""
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-loglevel", "error",
        "-i", file_path,
        "-af", "highpass=f=155,lowpass=f=4200,afftdn=nf=-31",   # Strip rumble, his
        "-f", "f32le",                                          # 32-bit float little-endian PCM
        "-acodec", "pcm_f32le",
        "-ac", "1",                                             # Downmix to mono
        "-ar", str(sample_rate),                                # Resample to 16kHz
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


def _transcribe_vad_buffer(ts_model, samples_list: list[np.ndarray], prev_text: str) -> str:
    """Runs Whisper/TheWhisper inference on a single VAD-segmented utterance."""
    if not samples_list:
        return ""

    audio = np.concatenate(samples_list)
    # Ignore ultra-short noise blips (< 0.15s) that can cause Whisper hallucinations
    if audio.size < int(DEFAULT_SAMPLE_RATE * 0.15):
        return ""

    result = ts_model.generate(
        audio,
        language=LANGUAGE,
        temperature=0.0,
        initial_prompt=None,
        condition_on_previous_text=False,
        # initial_prompt=prev_text[-200:] if prev_text else None,
    )
    mx.clear_cache()
    return result.text.strip()


def process_media(path: Path) -> None:
    out = path.with_suffix(".json")
    try:
        ts_model = get_ts_model()
        # Copy template so previous files' text doesn't accumulate in memory
        payload = dict(JSON_TEMPLATE)

        if USE_VAD_CHUNKING:

            # =================================================================
            # MODE 1: Silero VAD + Utterance-by-Utterance .generate()
            # Ideal for TheWhisper / Whisper MLX models on arbitrarily long files
            # =================================================================
            vad_iterator = get_vad_model()
            vad_iterator.reset_states()

            speech_buffer: list[np.ndarray] = []
            is_speaking = False
            prev_text = ""
            max_samples = DEFAULT_SAMPLE_RATE * MAX_UTTERANCE_SEC

            for pcm_frame in stream_audio_file(
                str(path),
                sample_rate=DEFAULT_SAMPLE_RATE,
                chunk_ms=VAD_WINDOW_MS,
            ):
                # Pad final partial frame at EOF to 512 samples so Silero VAD accepts it
                if pcm_frame.size < VAD_WINDOW_SAMPLES:
                    pcm_frame = np.pad(pcm_frame, (0, VAD_WINDOW_SAMPLES - pcm_frame.size))

                speech_dict = vad_iterator(torch.from_numpy(pcm_frame))

                if speech_dict:
                    if "start" in speech_dict:
                        is_speaking = True
                    elif "end" in speech_dict:
                        speech_buffer.append(pcm_frame)
                        text = _transcribe_vad_buffer(ts_model, speech_buffer, prev_text)
                        if text:
                            prefix = " " if payload["text"] else ""
                            print(prefix + text, end="|", flush=True)
                            payload["text"] += prefix + text
                            prev_text = text
                        speech_buffer.clear()
                        is_speaking = False
                        continue

                if is_speaking:
                    speech_buffer.append(pcm_frame)
                    # Safety flush if speaker doesn't pause within MAX_UTTERANCE_SEC
                    if len(speech_buffer) * VAD_WINDOW_SAMPLES >= max_samples:
                        text = _transcribe_vad_buffer(ts_model, speech_buffer, prev_text)
                        if text:
                            prefix = " " if payload["text"] else ""
                            print(prefix + text, end="|", flush=True)
                            payload["text"] += prefix + text
                            prev_text = text
                        speech_buffer.clear()

            # Flush any speech remaining at EOF
            if speech_buffer:
                text = _transcribe_vad_buffer(ts_model, speech_buffer, prev_text)
                if text:
                    prefix = " " if payload["text"] else ""
                    print(prefix + text, end="|", flush=True)
                    payload["text"] += prefix + text

        else:

            # =================================================================
            # MODE 2: Legacy Streaming Session (Voxtral Realtime models)
            # =================================================================

            # Feed chunks from any media file into the session
            session = ts_model.create_streaming_session(
                transcription_delay_ms=2400, max_tokens=sys.maxsize)

            # Generous cap so lookahead bursts never fall behind
            max_tokens_per_step = max(256, int(DEFAULT_CHUNK_MS * 32 / 1000))

            #max_tokens_per_step = int(DEFAULT_CHUNK_MS * 16 / 1000 + 1)
            #chunk_counter = 0
            for pcm_chunk in stream_audio_file(
                str(path),
                sample_rate=session.input_sample_rate,
                chunk_ms=DEFAULT_CHUNK_MS,
            ):
                # chunk_counter += 1

                # In theory session can be closed. For example, because of the long silence.
                # Re-create then - we still need to process samples.
                if session.done:
                    print("\n!!! SESSION IS DONE IN LOOP. RECREATE!!!\n")
                    session = ts_model.create_streaming_session(transcription_delay_ms=2400, max_tokens=sys.maxsize)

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
        raise e

    finally:
        # Clears temporary activation buffers ONLY; keeps _TS_MODEL weights in RAM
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
