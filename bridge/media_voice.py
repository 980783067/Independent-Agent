"""Run the local Mandarin Kokoro model and optionally write a WAV file."""
import json
import sys
from importlib.metadata import version
from pathlib import Path

import numpy as np
import soundfile as sf
from kokoro import KModel, KPipeline
from misaki.espeak import EspeakG2P

MODEL_ID = "hexgrad/Kokoro-82M-v1.1-zh"
MODEL_DIR = Path(__file__).resolve().parent / "models" / "kokoro-v1.1-zh"
SAMPLE_RATE = 24000
VOICE = "zf_001"


def main():
    model = KModel(
        repo_id=MODEL_ID, config=str(MODEL_DIR / "config.json"),
        model=str(MODEL_DIR / "kokoro-v1_1-zh.pth"),
    ).eval()
    en = EspeakG2P(language="en-us")
    pipeline = KPipeline(lang_code="z", repo_id=MODEL_ID, model=model, en_callable=lambda text: en(text)[0])
    audio_parts = [
        result.audio.numpy() for result in pipeline(sys.argv[1], voice=str(MODEL_DIR / f"{VOICE}.pt"))
        if result.audio is not None
    ]
    if not audio_parts:
        raise RuntimeError("Kokoro 未生成音频")
    audio = np.concatenate(audio_parts)
    if not audio.size or not np.isfinite(audio).all() or not np.any(audio):
        raise RuntimeError("Kokoro 未生成有效音频")
    if len(sys.argv) == 3:
        sf.write(sys.argv[2], audio, SAMPLE_RATE, subtype="PCM_16")
    print(json.dumps({
        "runtime": f"Python {sys.version.split()[0]}",
        "kokoro": version("kokoro"), "model": MODEL_ID, "voice": VOICE,
        "sample_rate": SAMPLE_RATE, "samples": len(audio),
    }))


if __name__ == "__main__":
    main()
