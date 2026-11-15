"""Runs tools/kronos_run.py for real with a tiny, randomly initialised Kronos.

Skipped unless PyTorch is installed, as it is inside .venv-kronos.
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

torch = pytest.importorskip("torch")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


@pytest.fixture(scope="module")
def tiny(tmp_path_factory):
    from app.kronos_model import Kronos, KronosTokenizer
    folder = tmp_path_factory.mktemp("kronos")
    torch.manual_seed(0)
    KronosTokenizer(d_in=6, d_model=32, n_heads=2, ff_dim=64, n_enc_layers=1, n_dec_layers=1,
                    ffn_dropout_p=0, attn_dropout_p=0, resid_dropout_p=0, s1_bits=4, s2_bits=4,
                    beta=0.05, gamma0=1.0, gamma=1.1, zeta=0.05, group_size=4).save_pretrained(folder / "tok")
    Kronos(s1_bits=4, s2_bits=4, n_layers=1, d_model=32, n_heads=2, ff_dim=64, ffn_dropout_p=0,
           attn_dropout_p=0, resid_dropout_p=0, token_dropout_p=0, learn_te=True).save_pretrained(folder / "model")
    return folder


def run(job):
    result = subprocess.run([sys.executable, str(ROOT / "tools" / "kronos_run.py")], input=json.dumps(job),
                            capture_output=True, text=True, timeout=300)
    return result, json.loads(result.stdout.strip().splitlines()[-1])


def candles(n=150, start=1_790_000_000, step=3600):
    out, price = [], 2600.0
    for i in range(n):
        close = price + ((i * 7919) % 11 - 5) * 0.8
        out.append([start + i * step, price, max(price, close) + 1, min(price, close) - 1, close, 100 + i])
        price = close
    return out


def test_forecast_returns_every_path(tiny):
    job = {"model": str(tiny / "model"), "tokenizer": str(tiny / "tok"), "max_context": 512,
           "horizon": 6, "samples": 4, "step": 3600, "candles": candles()}
    result, data = run(job)
    assert result.returncode == 0, data
    assert len(data["close"]) == 6 and len(data["paths"]) == 4
    assert all(len(p) == 6 for p in data["paths"])
    assert all(1000 < v < 5000 for v in data["close"])  # denormalised back to price


def test_failure_is_reported_as_json(tiny):
    result, data = run({"model": str(tiny / "missing"), "tokenizer": str(tiny / "tok"), "max_context": 512,
                        "horizon": 3, "samples": 2, "step": 3600, "candles": candles()})
    assert result.returncode == 1 and "error" in data
