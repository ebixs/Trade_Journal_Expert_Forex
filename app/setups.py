"""Setup of each trade: chosen by the trader, or guessed from the M15 candles before entry.

The expert sends closed candles of every symbol traded recently, whatever chart it sits on.
The guess reads trend and range the way price-action traders describe them; it cannot see
the trader's intent, so a setup chosen in the trade's note always wins.
"""
import bisect
import time

TF, TF_SECONDS = "M15", 900
REQUEST_BARS = 5000      # about 52 days of M15 on the first request
MAX_SYMBOLS = 6
RECENT_DAYS = 120
MIN_BARS = 30

SETUPS = {
    "pullback": "پول‌بک در جهت روند",
    "breakout": "شکست سقف یا کف",
    "range_fade": "برگشت از لبه رنج",
    "reversal": "خلاف روند یا برگشت روند",
    "second_entry": "ورود دوم",
    "other": "سایر",
}
AUTO_HINT = {
    "pullback": "ورود در جهت روند بعد از اصلاح قیمت",
    "breakout": "ورود هم‌زمان با شکستن سقف یا کف ۲۰ کندل اخیر",
    "range_fade": "ورود نزدیک لبه رنج، رو به وسط رنج",
    "reversal": "ورود خلاف شیب روند",
    "second_entry": "تلاش دوم برای ورود در همان جهت، بعد از شکست تلاش اول. فقط دستی ثبت می‌شود",
    "other": "هیچ‌کدام از الگوها روشن نبود",
}


def store_candles(conn, sets: list, offset: int) -> int:
    stored = 0
    for item in sets:
        if item.tf != TF or not item.symbol:
            continue
        for t, o, h, l, c, v in item.bars:
            if not (h >= max(o, c, l) and l <= min(o, c) and l > 0):
                continue  # broken bar
            conn.execute(
                """INSERT INTO candles VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(symbol,tf,time_utc)
                   DO UPDATE SET open=excluded.open,high=excluded.high,low=excluded.low,
                   close=excluded.close,volume=excluded.volume""",
                (item.symbol, TF, int(t) - offset, int(t), o, h, l, c, v))
            stored += 1
    return stored


def candle_requests(conn, now: int | None = None) -> list:
    """Reply lines asking the expert for new closed candles of recently traded symbols."""
    now = int(time.time()) if now is None else now
    rows = conn.execute(
        """SELECT symbol, MAX(time_utc) t FROM deals WHERE type IN('buy','sell') AND symbol!=''
           AND time_utc>=? GROUP BY symbol ORDER BY t DESC LIMIT ?""",
        (now - RECENT_DAYS * 86400, MAX_SYMBOLS)).fetchall()
    lines = []
    for row in rows:
        last = conn.execute("SELECT MAX(time_raw) t FROM candles WHERE symbol=? AND tf=?",
                            (row["symbol"], TF)).fetchone()["t"] or 0
        lines.append(f"CANDLES|{row['symbol']}|{TF}|{last}|{REQUEST_BARS}")
    return lines


def load_candles(conn, symbols) -> dict:
    out = {}
    for symbol in symbols:
        out[symbol] = [dict(r) for r in conn.execute(
            "SELECT time_utc,open,high,low,close FROM candles WHERE symbol=? AND tf=? ORDER BY time_utc",
            (symbol, TF))]
    return out


def _ema(values: list, span: int) -> list:
    k, out = 2 / (span + 1), [values[0]]
    for v in values[1:]:
        out.append(out[-1] + k * (v - out[-1]))
    return out


def context(bars: list) -> dict | None:
    """Trend, range and volatility from the closed bars before an entry (oldest first)."""
    if len(bars) < MIN_BARS:
        return None
    closes = [b["close"] for b in bars]
    ema = _ema(closes, 20)
    ranges = [max(b["high"], p["close"]) - min(b["low"], p["close"]) for p, b in zip(bars, bars[1:])]
    atr = sum(ranges[-14:]) / 14
    if atr <= 0:
        return None
    slope = (ema[-1] - ema[-11]) / atr
    trend = "up" if slope > 0.6 else "down" if slope < -0.6 else "range"
    last20 = bars[-20:]
    return {"trend": trend, "slope": round(slope, 2), "atr": atr, "ema": ema[-1],
            "high": max(b["high"] for b in last20), "low": min(b["low"] for b in last20)}


def classify(side: str, entry: float, ctx: dict | None) -> tuple[str, str] | None:
    if ctx is None or not entry:
        return None
    buy = side == "buy"
    atr, high, low = ctx["atr"], ctx["high"], ctx["low"]
    broke = entry >= high - 0.15 * atr if buy else entry <= low + 0.15 * atr
    with_trend = ctx["trend"] == ("up" if buy else "down")
    trend_fa = {"up": "روند صعودی", "down": "روند نزولی", "range": "بازار رنج"}[ctx["trend"]]
    if ctx["trend"] != "range" and not with_trend:
        return "reversal", f"{trend_fa} در M15 و ورود خلاف آن"
    if broke:
        return "breakout", f"{trend_fa} و ورود روی شکست {'سقف' if buy else 'کف'} ۲۰ کندل اخیر"
    if with_trend:
        return "pullback", f"{trend_fa} و ورود بعد از اصلاح، {abs(entry - ctx['ema']) / atr:.1f} ATR از میانگین ۲۰"
    width = high - low
    place = (entry - low) / width if width > 0 else 0.5
    if (buy and place <= 0.3) or (not buy and place >= 0.7):
        return "range_fade", f"بازار رنج و ورود نزدیک {'کف' if buy else 'سقف'} رنج"
    return "other", "بازار رنج و ورود وسط رنج"


def attach(trades: list, candles: dict, notes: dict) -> None:
    """Adds setup, setup_label, setup_source and setup_reason to each trade, in place."""
    times = {s: [b["time_utc"] for b in rows] for s, rows in candles.items()}
    for trade in trades:
        note = notes.get((trade["account_id"], trade["position_id"]), {})
        manual = (note.get("setup") or "").strip()
        rows, keys = candles.get(trade["symbol"], []), times.get(trade["symbol"], [])
        cut = bisect.bisect_right(keys, trade["open_time"] - TF_SECONDS)  # bars closed before entry
        guess = classify(trade["side"], trade["entry_price"], context(rows[max(cut - 60, 0):cut]))
        trade["setup_auto"] = guess[0] if guess else None
        trade["setup_reason"] = guess[1] if guess else ""
        if manual:
            trade["setup"], trade["setup_source"] = manual, "manual"
        elif guess:
            trade["setup"], trade["setup_source"] = guess[0], "auto"
        else:
            trade["setup"], trade["setup_source"] = None, None
        trade["setup_label"] = SETUPS.get(trade["setup"], trade["setup"]) if trade["setup"] else "نامعلوم"
