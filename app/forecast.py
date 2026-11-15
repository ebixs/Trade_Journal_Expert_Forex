"""Kronos forecasts: candle storage, a separate model environment, scheduling and scoring.

The model runs in its own Python environment (.venv-kronos) through tools/kronos_run.py,
so PyTorch never loads into the journal server. Every forecast is scored against the
candles that follow it, so the dashboard shows how useful the model really is.
"""
import hashlib
import json
import math
import os
import platform
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import db

ROOT = Path(__file__).resolve().parent.parent
ENV_DIR = ROOT / ".venv-kronos"
REQUIREMENTS = ROOT / "requirements-kronos.txt"
RUNNER = ROOT / "tools" / "kronos_run.py"
TIMEFRAMES = {"M15": 900, "H1": 3600, "H4": 14400}
MODELS = {
    "mini": ("NeoQuasar/Kronos-mini", "NeoQuasar/Kronos-Tokenizer-2k", 2048),
    "small": ("NeoQuasar/Kronos-small", "NeoQuasar/Kronos-Tokenizer-base", 512),
    "base": ("NeoQuasar/Kronos-base", "NeoQuasar/Kronos-Tokenizer-base", 512),
}
LOOKBACK = 400
MIN_CONTEXT = 120
REQUEST_BARS = 500
FRESH_STEPS = 2          # a forecast counts for a trade opened up to this many candles later
CONFIDENT = 0.75         # share of sampled paths that must agree
NO_WINDOW = 0x08000000 if os.name == "nt" else 0

def settings(conn) -> dict:
    return db.get_settings(conn)["kronos"]


# --- candles from the expert -------------------------------------------------

def store_candles(conn, sets: list, offset: int) -> int:
    stored = 0
    for item in sets:
        if item.tf not in TIMEFRAMES or not item.symbol:
            continue
        for bar in item.bars:
            t, o, h, l, c, v = bar
            if not (h >= max(o, c, l) and l <= min(o, c) and l > 0):
                continue  # broken bar
            conn.execute(
                """INSERT INTO candles VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(symbol,tf,time_utc)
                   DO UPDATE SET open=excluded.open,high=excluded.high,low=excluded.low,
                   close=excluded.close,volume=excluded.volume""",
                (item.symbol, item.tf, int(t) - offset, int(t), o, h, l, c, v))
            stored += 1
    return stored


def candle_requests(conn) -> list:
    """Reply lines asking the expert for new closed candles."""
    config = settings(conn)
    if not config["enabled"]:
        return []
    lines = []
    for symbol in config["symbols"]:
        row = conn.execute("SELECT MAX(time_raw) t FROM candles WHERE symbol=? AND tf=?",
                           (symbol, config["timeframe"])).fetchone()
        last = row["t"] or 0
        lines.append(f"CANDLES|{symbol}|{config['timeframe']}|{last}|{REQUEST_BARS}")
    return lines


def load_candles(conn, symbol: str, tf: str, limit: int = LOOKBACK) -> list:
    rows = conn.execute(
        "SELECT * FROM candles WHERE symbol=? AND tf=? ORDER BY time_utc DESC LIMIT ?",
        (symbol, tf, limit)).fetchall()
    return [dict(r) for r in reversed(rows)]


# --- the separate model environment ------------------------------------------

def env_python() -> Path:
    return ENV_DIR / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def requirements_digest() -> str:
    return hashlib.sha1(REQUIREMENTS.read_bytes()).hexdigest()


def installed() -> bool:
    marker = ENV_DIR / "ready"
    return env_python().exists() and marker.exists() and marker.read_text() == requirements_digest()


def apple_silicon() -> bool:
    if platform.system() != "Darwin":
        return False
    try:
        out = subprocess.run(["/usr/sbin/sysctl", "-n", "hw.optional.arm64"], capture_output=True,
                             text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return out.strip() == "1"


def python_request() -> str:
    """A native Python on Apple Silicon even when the journal itself runs under Rosetta,
    because PyTorch publishes no recent Intel macOS builds."""
    return "cpython-3.12-macos-aarch64-none" if apple_silicon() else "3.12"


def network_env(config: dict, proxy: str) -> dict:
    env = dict(os.environ)
    if proxy:
        env["HTTPS_PROXY"] = env["HTTP_PROXY"] = proxy
    if config.get("hf_endpoint"):
        env["HF_ENDPOINT"] = config["hf_endpoint"]
    env["HF_HOME"] = str(ROOT / "data" / "kronos-cache")
    env["HF_HUB_DISABLE_TELEMETRY"] = "1"
    return env


class Installer:
    """Builds .venv-kronos with uv in the background and records each step in a log."""

    def __init__(self, data_dir: Path):
        self.log_path = data_dir / "kronos-install.log"
        self.thread = None
        self.error = ""

    @property
    def running(self) -> bool:
        return bool(self.thread and self.thread.is_alive())

    def log_tail(self, lines: int = 12) -> str:
        try:
            return "\n".join(self.log_path.read_text(encoding="utf-8").splitlines()[-lines:])
        except OSError:
            return ""

    def start(self, proxy: str = "") -> bool:
        if self.running:
            return False
        self.error = ""
        self.thread = threading.Thread(target=self._run, args=(proxy,), daemon=True)
        self.thread.start()
        return True

    def _step(self, command: list, env: dict, log) -> None:
        log.write(f"\n$ {' '.join(command)}\n")
        log.flush()
        result = subprocess.run(command, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
                                timeout=1800, creationflags=NO_WINDOW)
        if result.returncode:
            raise RuntimeError(f"step failed with code {result.returncode}")

    def _run(self, proxy: str) -> None:
        self.log_path.parent.mkdir(exist_ok=True)
        env = network_env({}, proxy)
        with self.log_path.open("w", encoding="utf-8") as log:
            try:
                uv = [sys.executable, "-m", "uv"]
                self._step([sys.executable, "-m", "pip", "install", "-q", "uv"], env, log)
                self._step([*uv, "venv", "--allow-existing", "--python", python_request(), str(ENV_DIR)], env, log)
                self._step([*uv, "pip", "install", "--python", str(env_python()), "-r", str(REQUIREMENTS)], env, log)
                self._step([str(env_python()), "-c", "import torch, einops, huggingface_hub; print('torch', torch.__version__)"], env, log)
                (ENV_DIR / "ready").write_text(requirements_digest())
                log.write("\nKronos environment is ready.\n")
            except Exception as error:  # the dashboard shows the log, so keep going
                self.error = str(error)
                log.write(f"\nInstall failed: {error}\n")


# --- running the model -------------------------------------------------------

class RunError(Exception):
    pass


def run_model(job: dict, config: dict, proxy: str, python=None, timeout: int = 900) -> dict:
    python = str(python or env_python())
    try:
        result = subprocess.run([python, str(RUNNER)], input=json.dumps(job), capture_output=True,
                                text=True, encoding="utf-8", timeout=timeout, cwd=ROOT,
                                env=network_env(config, proxy), creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise RunError("Kronos took too long")
    except OSError as error:
        raise RunError(f"Kronos could not start: {error}")
    lines = [line for line in result.stdout.splitlines() if line.startswith("{")]
    if result.returncode or not lines:
        raise RunError((result.stderr.strip().splitlines() or ["unknown error"])[-1][:300])
    data = json.loads(lines[-1])
    if "error" in data:
        raise RunError(data["error"][:300])
    return data


def build_job(candles: list, config: dict) -> dict:
    repo, tokenizer, context = MODELS[config["model"]]
    return {
        "model": config.get("model_dir") or repo, "tokenizer": config.get("tokenizer_dir") or tokenizer,
        "max_context": context, "horizon": config["horizon"], "samples": config["samples"],
        "step": TIMEFRAMES[config["timeframe"]],
        "candles": [[c["time_utc"], c["open"], c["high"], c["low"], c["close"], c["volume"]] for c in candles],
    }


def store_forecast(conn, symbol: str, config: dict, candles: list, result: dict, now: int) -> None:
    base = candles[-1]
    paths = result["paths"]
    up = sum(1 for path in paths if path[-1] > base["close"]) / len(paths)
    with conn:
        conn.execute(
            """INSERT OR REPLACE INTO forecasts(symbol,tf,base_time,base_close,horizon,model,created_at,
                 mean_close,mean_high,mean_low,paths,up_share,seconds) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (symbol, config["timeframe"], base["time_utc"], base["close"], config["horizon"], config["model"],
             now, json.dumps(result["close"]), json.dumps(result["high"]), json.dumps(result["low"]),
             json.dumps(paths), up, result.get("seconds")))


def due_symbols(conn, config: dict) -> list:
    """Symbols with a newly closed candle that has no forecast yet."""
    due = []
    for symbol in config["symbols"]:
        row = conn.execute("SELECT COUNT(*) n, MAX(time_utc) t FROM candles WHERE symbol=? AND tf=?",
                           (symbol, config["timeframe"])).fetchone()
        if row["n"] < MIN_CONTEXT:
            continue
        done = conn.execute("SELECT 1 FROM forecasts WHERE symbol=? AND tf=? AND base_time=? AND model=?",
                            (symbol, config["timeframe"], row["t"], config["model"])).fetchone()
        if not done:
            due.append(symbol)
    return due


class Scheduler(threading.Thread):
    def __init__(self, conn_factory, installer: Installer):
        super().__init__(daemon=True)
        self.conn_factory, self.installer = conn_factory, installer
        self.stop_event, self.wake = threading.Event(), threading.Event()
        self.last_error, self.last_run, self.busy = "", None, ""

    def run(self) -> None:
        conn = self.conn_factory()
        while not self.stop_event.is_set():
            try:
                self.tick(conn)
            except Exception as error:
                self.last_error = str(error)[:300]
            self.wake.wait(20)
            self.wake.clear()

    def tick(self, conn, runner=run_model, now=None) -> None:
        config = settings(conn)
        if not config["enabled"] or not (installed() or runner is not run_model):
            return
        proxy = db.get_settings(conn).get("proxy", "")
        for symbol in due_symbols(conn, config):
            candles = load_candles(conn, symbol, config["timeframe"], LOOKBACK)
            self.busy = symbol
            try:
                result = runner(build_job(candles, config), config, proxy)
                store_forecast(conn, symbol, config, candles, result, int(now or time.time()))
                self.last_error, self.last_run = "", int(time.time())
            except RunError as error:
                self.last_error = f"{symbol}: {error}"
                break  # the same problem would repeat for every symbol
            finally:
                self.busy = ""


# --- scoring -------------------------------------------------------------------

def _p_value(hits: int, n: int) -> float:
    """Two-sided binomial test against a coin flip."""
    if n == 0:
        return 1.0
    if n > 300:
        z = (abs(hits - n / 2) - 0.5) / math.sqrt(n / 4)
        return max(min(math.erfc(z / math.sqrt(2)), 1.0), 0.0)
    k = max(hits, n - hits)
    tail = sum(math.comb(n, i) for i in range(k, n + 1)) / 2 ** n
    return min(1.0, 2 * tail)


def evaluate(conn, symbol: str, tf: str) -> list:
    """Every forecast for a symbol, with its outcome once enough candles have closed."""
    closes = conn.execute("SELECT time_utc, close FROM candles WHERE symbol=? AND tf=? ORDER BY time_utc",
                          (symbol, tf)).fetchall()
    times = [r["time_utc"] for r in closes]
    index = {t: i for i, t in enumerate(times)}
    out = []
    for f in conn.execute("SELECT * FROM forecasts WHERE symbol=? AND tf=? ORDER BY base_time", (symbol, tf)):
        f = dict(f)
        mean = json.loads(f["mean_close"])
        f["pred_move"] = (mean[-1] - f["base_close"]) / f["base_close"] * 100
        f["direction"] = 1 if mean[-1] > f["base_close"] else -1 if mean[-1] < f["base_close"] else 0
        i = index.get(f["base_time"])
        later = [closes[j]["close"] for j in range(i + 1, min(i + 1 + f["horizon"], len(closes)))] if i is not None else []
        f["complete"] = len(later) == f["horizon"]
        if f["complete"]:
            actual = later[-1] - f["base_close"]
            f["actual_move"] = actual / f["base_close"] * 100
            f["hit"] = None if actual == 0 or f["direction"] == 0 else (actual > 0) == (f["direction"] > 0)
            f["mae"] = sum(abs(p - a) for p, a in zip(mean, later)) / len(later)
            f["naive_mae"] = sum(abs(f["base_close"] - a) for a in later) / len(later)
        f["agreement"] = max(f["up_share"], 1 - f["up_share"])
        for key in ("mean_close", "mean_high", "mean_low", "paths"):
            f.pop(key)
        out.append(f)
    return out


def scorecard(rows: list) -> dict:
    done = [r for r in rows if r["complete"] and r["hit"] is not None]
    confident = [r for r in done if r["agreement"] >= CONFIDENT]
    hits = sum(r["hit"] for r in done)
    mae = sum(r["mae"] for r in done)
    naive = sum(r["naive_mae"] for r in done)
    p = _p_value(hits, len(done))
    return {
        "forecasts": len(rows), "scored": len(done),
        "hit_rate": round(hits / len(done) * 100, 1) if done else None,
        "confident": len(confident),
        "confident_hit_rate": round(sum(r["hit"] for r in confident) / len(confident) * 100, 1) if confident else None,
        "skill": round((1 - mae / naive) * 100, 1) if naive else None,
        "p_value": round(p, 3),
        "meaningful": len(done) >= 30 and p < 0.05,
    }


def latest(conn, symbol: str, tf: str):
    row = conn.execute("SELECT * FROM forecasts WHERE symbol=? AND tf=? ORDER BY base_time DESC LIMIT 1",
                       (symbol, tf)).fetchone()
    if not row:
        return None
    f = dict(row)
    for key in ("mean_close", "mean_high", "mean_low", "paths"):
        f[key] = json.loads(f[key])
    f["pred_move"] = (f["mean_close"][-1] - f["base_close"]) / f["base_close"] * 100
    return f


def chart_lines(conn) -> list:
    """Short English lines for the chart; the chart font cannot shape Persian."""
    config = settings(conn)
    if not config["enabled"]:
        return []
    lines = []
    for symbol in config["symbols"]:
        f = latest(conn, symbol, config["timeframe"])
        if not f:
            continue
        paths = len(f["paths"])
        up = round(f["up_share"] * paths)
        text = (f"Kronos {symbol} {config['timeframe']}: {f['pred_move']:+.2f}% in {f['horizon']} bars, "
                f"{up}/{paths} paths up").replace("|", " ")
        lines.append(f"INFO|{text}")
    return lines


def align_trades(conn, trades: list) -> list:
    """Marks each closed trade as with or against the newest fresh forecast for its symbol."""
    marked = []
    for trade in trades:
        if not trade["closed"]:
            continue
        row = conn.execute(
            "SELECT tf, base_time, base_close, mean_close FROM forecasts WHERE symbol=? AND base_time<=? "
            "ORDER BY base_time DESC LIMIT 1", (trade["symbol"], trade["open_time"])).fetchone()
        if not row or trade["open_time"] - row["base_time"] > TIMEFRAMES.get(row["tf"], 3600) * (FRESH_STEPS + 1):
            continue
        end = json.loads(row["mean_close"])[-1]
        if end == row["base_close"]:
            continue
        up = end > row["base_close"]
        marked.append({**trade, "with_kronos": up == (trade["side"] == "buy")})
    return marked
