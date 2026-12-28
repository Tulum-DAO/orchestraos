"""Speaker embeddings for voiceprint.py, run in the voiceprint venv (speechbrain + torchaudio), never imported.

    voice_embed.py <request.json> <out.json>

request: {"audio": path, "clips": {label: [[start, end], ...]}, "model_dir": dir}. Each clip is decoded on
its own (ffmpeg -ss/-t, 16 kHz mono), so a long recording is never held in memory whole. out: {label:
unit vector as a list}. The model is speechbrain/spkrec-ecapa-voxceleb (about 80 MB), cached in model_dir.
"""
import json
import subprocess
import sys

import numpy as np
import torch
from speechbrain.inference.speaker import EncoderClassifier

RATE = 16000


def clip(audio, start, end):
    raw = subprocess.run(["ffmpeg", "-v", "quiet", "-ss", str(start), "-t", str(end - start), "-i", audio,
                          "-ac", "1", "-ar", str(RATE), "-f", "s16le", "-"],
                         capture_output=True, check=True, stdin=subprocess.DEVNULL).stdout
    return np.frombuffer(raw, np.int16).astype(np.float32) / 32768


def main(req_path, out_path):
    torch.set_num_threads(2)
    with open(req_path) as f:
        req = json.load(f)
    enc = EncoderClassifier.from_hparams(source="speechbrain/spkrec-ecapa-voxceleb", savedir=req["model_dir"],
                                         run_opts={"device": "cpu"})
    out = {}
    for label, clips in req["clips"].items():
        audio = np.concatenate([clip(req["audio"], s, e) for s, e in clips]) if clips else np.zeros(0, np.float32)
        if audio.size < RATE:
            out[label] = None
            continue
        with torch.no_grad():
            v = enc.encode_batch(torch.from_numpy(audio).unsqueeze(0)).squeeze().numpy()
        out[label] = (v / (np.linalg.norm(v) or 1.0)).round(6).tolist()
    with open(out_path, "w") as f:
        json.dump(out, f)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2]))
