"""Runs one Kronos forecast. Reads a JSON job on stdin and prints one JSON line.

Started by the journal inside .venv-kronos, so PyTorch never loads into the server.
Job: {model, tokenizer, max_context, horizon, samples, step, candles: [[t,o,h,l,c,v], ...]}
Reply: {close, high, low, paths, seconds, device} or {error}
"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def forecast(job: dict) -> dict:
    import numpy as np
    import pandas as pd
    import torch

    from app.kronos_model import Kronos, KronosTokenizer, auto_regressive_inference, calc_time_stamps

    started = time.time()
    device = "mps" if torch.backends.mps.is_available() else "cuda:0" if torch.cuda.is_available() else "cpu"
    tokenizer = KronosTokenizer.from_pretrained(job["tokenizer"]).to(device).eval()
    model = Kronos.from_pretrained(job["model"]).to(device).eval()

    bars = np.array(job["candles"], dtype=np.float64)
    times = pd.Series(pd.to_datetime(bars[:, 0], unit="s"))
    future = pd.Series(pd.to_datetime(bars[-1, 0] + job["step"] * np.arange(1, job["horizon"] + 1), unit="s"))
    prices = bars[:, 1:5]
    volume = bars[:, 5:6]
    x = np.hstack([prices, volume, volume * prices.mean(axis=1, keepdims=True)]).astype(np.float32)
    mean, std = x.mean(axis=0), x.std(axis=0)
    x = np.clip((x - mean) / (std + 1e-5), -5, 5)

    as_tensor = lambda a: torch.from_numpy(np.asarray(a, dtype=np.float32)[np.newaxis]).to(device)
    samples = auto_regressive_inference(
        tokenizer, model, as_tensor(x), as_tensor(calc_time_stamps(times).values),
        as_tensor(calc_time_stamps(future).values), job["max_context"], job["horizon"],
        clip=5, T=1.0, top_k=0, top_p=0.9, sample_count=job["samples"], keep_samples=True)
    paths = samples[0, :, -job["horizon"]:, :] * (std + 1e-5) + mean   # samples x horizon x 6
    average = paths.mean(axis=0)
    round_list = lambda values: [round(float(v), 6) for v in values]
    return {
        "close": round_list(average[:, 3]), "high": round_list(average[:, 1]), "low": round_list(average[:, 2]),
        "paths": [round_list(p[:, 3]) for p in paths],
        "seconds": round(time.time() - started, 2), "device": device,
    }


def main() -> None:
    try:
        print(json.dumps(forecast(json.load(sys.stdin))))
    except Exception as error:  # the journal shows this message on the Kronos page
        print(json.dumps({"error": f"{type(error).__name__}: {error}"}))
        sys.exit(1)


if __name__ == "__main__":
    main()
