"""Master scores: three lenses from trading and investing books, applied to the journal.

Van Tharp: system quality (SQN) from R multiples, and a Monte Carlo of what the same
R distribution can do next. Al Brooks: the trader's equation for each setup. Warren
Buffett: the circle of competence, where the record shows an edge and where it does not.
"""
import math
import random
from collections import defaultdict

from .analytics import session_of
from .setups import SETUPS

MIN_SAMPLE = 15
SQN_GRADES = [(1.6, "ضعیف، معامله با آن سخت است"), (2.0, "زیر متوسط"), (2.5, "متوسط"),
              (3.0, "خوب"), (5.1, "عالی"), (7.0, "بسیار عالی"), (math.inf, "بی‌نقص (احتمالاً نمونه کم است)")]


def _r_trades(trades: list) -> list:
    return sorted((t for t in trades if t["closed"] and t["r_multiple"] is not None), key=lambda t: t["close_time"])


def _pct(sorted_values: list, q: float) -> float:
    if not sorted_values:
        return 0.0
    i = min(int(q * (len(sorted_values) - 1) + 0.5), len(sorted_values) - 1)
    return sorted_values[i]


# --- Van Tharp ---------------------------------------------------------------------
def sqn(rs: list) -> dict | None:
    n = len(rs)
    if n < 2:
        return None
    mean = sum(rs) / n
    sd = math.sqrt(sum((r - mean) ** 2 for r in rs) / (n - 1))
    if sd == 0:
        return None
    value = math.sqrt(min(n, 100)) * mean / sd
    grade = next(label for edge, label in SQN_GRADES if value < edge) if value >= 0 else "منفی، سیستم امید ضرر دارد"
    return {"value": round(value, 2), "grade": grade, "n": n, "expectancy_r": round(mean, 3), "sd_r": round(sd, 3)}


def monte_carlo(rs: list, risk_pct: float = 1.0, horizon: int = 100, runs: int = 2000,
                target_pct: float = 30, ruin_pct: float = 20, seed: int = 7) -> dict | None:
    """Resamples the trader's own R results into many possible futures of `horizon` trades."""
    if len(rs) < MIN_SAMPLE:
        return None
    rng, risk = random.Random(seed), risk_pct / 100
    finals, drawdowns, streaks, hit, ruined = [], [], [], 0, 0
    columns = [[] for _ in range(horizon)]
    for _ in range(runs):
        equity, peak, worst, streak, longest, reached = 1.0, 1.0, 0.0, 0, 0, False
        for step in range(horizon):
            r = rng.choice(rs)
            equity *= max(1 + r * risk, 0.0)
            peak = max(peak, equity)
            worst = max(worst, 1 - equity / peak)
            streak = streak + 1 if r < 0 else 0
            longest = max(longest, streak)
            reached = reached or equity >= 1 + target_pct / 100
            columns[step].append(equity)
        finals.append(equity - 1)
        drawdowns.append(worst)
        streaks.append(longest)
        hit += reached
        ruined += worst >= ruin_pct / 100
    finals.sort(), drawdowns.sort(), streaks.sort()
    fan = []
    steps = list(range(0, horizon, max(horizon // 50, 1)))
    if steps[-1] != horizon - 1:
        steps.append(horizon - 1)
    for step in steps:
        col = sorted(columns[step])
        fan.append({"step": step + 1, "p5": round((_pct(col, .05) - 1) * 100, 2),
                    "p50": round((_pct(col, .5) - 1) * 100, 2), "p95": round((_pct(col, .95) - 1) * 100, 2)})
    return {
        "runs": runs, "horizon": horizon, "risk_pct": risk_pct, "target_pct": target_pct, "ruin_pct": ruin_pct,
        "median_return": round(_pct(finals, .5) * 100, 1), "p5_return": round(_pct(finals, .05) * 100, 1),
        "p95_return": round(_pct(finals, .95) * 100, 1),
        "loss_chance": round(sum(f < 0 for f in finals) / runs * 100, 1),
        "dd_median": round(_pct(drawdowns, .5) * 100, 1), "dd_p95": round(_pct(drawdowns, .95) * 100, 1),
        "streak_median": _pct(streaks, .5), "streak_p95": _pct(streaks, .95),
        "target_chance": round(hit / runs * 100, 1), "ruin_chance": round(ruined / runs * 100, 1), "fan": fan,
    }


def tharp(trades: list, risk_pct: float, horizon: int, target_pct: float) -> dict:
    rs = [t["r_multiple"] for t in _r_trades(trades)]
    quality = sqn(rs)
    score = None if quality is None or len(rs) < MIN_SAMPLE else round(min(max(quality["value"], 0) / 3, 1) * 100)
    return {"sqn": quality, "monte_carlo": monte_carlo(rs, risk_pct, horizon, target_pct=target_pct),
            "score": score, "r_count": len(rs), "closed_count": sum(t["closed"] for t in trades)}


# --- Al Brooks ---------------------------------------------------------------------
def equation(rs: list) -> dict:
    wins, losses = [r for r in rs if r > 0], [-r for r in rs if r <= 0]
    n = len(rs)
    p = len(wins) / n if n else 0
    avg_win = sum(wins) / len(wins) if wins else 0
    avg_loss = sum(losses) / len(losses) if losses else 0
    value = p * avg_win - (1 - p) * avg_loss
    need = avg_loss / (avg_win + avg_loss) if avg_win + avg_loss > 0 else None
    return {"n": n, "win_rate": round(p * 100, 1), "avg_win_r": round(avg_win, 2), "avg_loss_r": round(avg_loss, 2),
            "equation_r": round(value, 3), "needed_win_rate": None if need is None else round(need * 100, 1),
            "reliable": n >= MIN_SAMPLE}


def brooks(trades: list) -> dict:
    by_setup = defaultdict(list)
    for t in _r_trades(trades):
        by_setup[t.get("setup") or "unknown"].append(t)
    rows = []
    for key, group in by_setup.items():
        label = "نامعلوم" if key == "unknown" else SETUPS.get(key, key)
        rows.append({"setup": key, "label": label, **equation([t["r_multiple"] for t in group])})
    rows.sort(key=lambda r: (-r["reliable"], -r["equation_r"]))
    good = {r["setup"] for r in rows if r["reliable"] and r["equation_r"] > 0}
    recent = _r_trades(trades)[-50:]
    judged = [t for t in recent if any(r["setup"] == (t.get("setup") or "unknown") and r["reliable"] for r in rows)]
    score = round(sum((t.get("setup") or "unknown") in good for t in judged) / len(judged) * 100) if judged else None
    overall = equation([t["r_multiple"] for t in _r_trades(trades)])
    return {"setups": rows, "overall": overall, "score": score, "judged": len(judged),
            "labels": SETUPS}


# --- Warren Buffett ----------------------------------------------------------------
DIMENSIONS = [
    ("setup", "ستاپ", lambda t: t.get("setup_label") or "نامعلوم"),
    ("symbol", "نماد", lambda t: t["symbol"]),
    ("session", "سشن", lambda t: session_of(t["open_time"])),
    ("side", "جهت", lambda t: "خرید" if t["side"] == "buy" else "فروش"),
]


def _cell(group: list) -> dict:
    n = len(group)
    net = sum(t["net"] for t in group)
    exp = net / n if n else 0
    verdict = "unknown" if n < MIN_SAMPLE else "inside" if exp > 0 else "outside"
    return {"n": n, "net": round(net, 2), "expectancy": round(exp, 2),
            "win_rate": round(sum(t["net"] > 0 for t in group) / n * 100, 1) if n else 0, "verdict": verdict}


def buffett(trades: list) -> dict:
    closed = sorted((t for t in trades if t["closed"]), key=lambda t: t["close_time"])
    dims = []
    for key, title, pick in DIMENSIONS:
        groups = defaultdict(list)
        for t in closed:
            groups[pick(t)].append(t)
        cells = sorted(({"name": name, **_cell(g)} for name, g in groups.items()), key=lambda c: -c["expectancy"])
        dims.append({"key": key, "title": title, "cells": cells})
    # A trade sits inside the circle when its setup and session together have a proven edge.
    combo = lambda t: (t.get("setup_label") or "نامعلوم", session_of(t["open_time"]))
    groups = defaultdict(list)
    for t in closed:
        groups[combo(t)].append(t)
    cells = {k: _cell(g) for k, g in groups.items()}
    combos = sorted(({"setup": k[0], "session": k[1], **v} for k, v in cells.items()), key=lambda c: -c["expectancy"])
    recent = closed[-30:]
    known = [t for t in recent if cells[combo(t)]["verdict"] != "unknown"]
    inside = [t for t in known if cells[combo(t)]["verdict"] == "inside"]
    outside_all = [t for t in closed if cells[combo(t)]["verdict"] == "outside"]
    return {
        "dimensions": dims, "combos": combos, "score": round(len(inside) / len(known) * 100) if known else None,
        "recent": len(recent), "recent_known": len(known), "recent_inside": len(inside),
        "outside_net": round(sum(t["net"] for t in outside_all), 2), "outside_count": len(outside_all),
        "min_sample": MIN_SAMPLE,
    }


def build(trades: list, risk_pct: float = 1.0, horizon: int = 100, target_pct: float = 30) -> dict:
    return {"tharp": tharp(trades, risk_pct, horizon, target_pct), "brooks": brooks(trades),
            "buffett": buffett(trades), "min_sample": MIN_SAMPLE}
