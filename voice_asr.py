#!/usr/bin/env python3
"""Offline local SenseVoice ASR helper for TechHub voice messages (zero cloud API)."""
import json
import os
import re
import subprocess
import sys

MODEL_DIR = os.environ.get("TECH_HUB_ASR_MODEL_DIR", os.path.join(os.path.dirname(__file__), "sensevoice"))
MODEL_PATH = os.path.join(MODEL_DIR, "model.int8.onnx")
TOKENS_PATH = os.path.join(MODEL_DIR, "tokens.txt")
TAG_RE = re.compile(r"<\|[^|>]*\|>")


def decode_to_pcm16k(src_path: str):
    cmd = [
        "ffmpeg", "-v", "error", "-nostdin", "-protocol_whitelist", "pipe", "-i", "pipe:0",
        "-t", "120", "-ac", "1", "-ar", "16000", "-f", "f32le", "pipe:1",
    ]
    with open(src_path, "rb") as audio:
        res = subprocess.run(cmd, stdin=audio, capture_output=True, timeout=20)
    if res.returncode != 0 or not res.stdout:
        return None, 0
    import numpy as np
    samples = np.frombuffer(res.stdout, dtype=np.float32)
    duration_ms = int(round(len(samples) / 16.0))
    return samples, duration_ms


def main():
    if len(sys.argv) < 2:
        print(json.dumps({"ok": False, "error": "usage: voice_asr.py <audio_path>"}))
        return 1
    src = sys.argv[1]
    if not os.path.isfile(src):
        print(json.dumps({"ok": False, "error": "file not found"}))
        return 1
    try:
        samples, duration_ms = decode_to_pcm16k(src)
        if samples is None or len(samples) < 800:
            print(json.dumps({"ok": True, "text": "", "duration_ms": duration_ms}))
            return 0
        import numpy as np
        if float(np.max(np.abs(samples))) < 1e-4:
            print(json.dumps({"ok": True, "text": "", "duration_ms": duration_ms}))
            return 0
        import sherpa_onnx
        rec = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=MODEL_PATH,
            tokens=TOKENS_PATH,
            num_threads=2,
            use_itn=True,
            language="auto",
        )
        stream = rec.create_stream()
        stream.accept_waveform(16000, samples.tolist())
        rec.decode_stream(stream)
        raw = getattr(stream.result, "text", "") or ""
        cleaned = TAG_RE.sub("", raw).strip()
        print(json.dumps({"ok": True, "text": cleaned, "duration_ms": duration_ms}, ensure_ascii=False))
        return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc), "text": "", "duration_ms": 0}, ensure_ascii=False))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
