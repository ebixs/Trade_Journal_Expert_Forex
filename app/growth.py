"""Profit withdrawal rule.

When the balance grows by target_pct over its base, part of the profit is taken out and the
rest stays to compound. The share taken is withdraw_pct / target_pct of the profit, so the
default 30 / 10 takes a third: at exactly +30% that is 10% of the base.

The base is the balance after the last withdrawal. Deposits raise it, because a deposit is not
growth. The journal only reads the account, so it suggests and tracks; the trader withdraws.
"""
import math

EPS = 0.005


def balance_events(deals: list) -> list:
    """(time, kind, amount) in time order. Every deal changes the balance by its own amounts."""
    rows = []
    for d in sorted(deals, key=lambda d: (d["time_utc"], d["deal_id"])):
        if d["type"] == "balance":
            if abs(d["profit"]) >= EPS:
                rows.append((d["time_utc"], "deposit" if d["profit"] > 0 else "withdrawal", d["profit"]))
        elif d["type"] in ("buy", "sell"):
            amount = d["profit"] + d["commission"] + d["swap"] + d["fee"]
            if abs(amount) >= EPS:
                rows.append((d["time_utc"], "trade", amount))
    return rows


def _rates(growth: float, since: int, now: int, target: float, reached: bool):
    """Average monthly growth since the base was set, and days left at that pace."""
    days = (now - since) / 86400
    if days < 7 or growth <= -1:
        return None, None
    daily = (1 + growth) ** (1 / days) - 1
    monthly = (1 + daily) ** 30 - 1
    eta = None
    if not reached and daily > 0:
        eta = max(math.log(1 + target) / math.log(1 + daily) - days, 0)
    return round(monthly * 100, 2), None if eta is None else round(eta)


def plan(deals: list, balance: float, settings: dict, now: int) -> dict:
    target = settings["target_pct"] / 100
    share = settings["withdraw_pct"] / settings["target_pct"]
    events = balance_events(deals)
    start = balance - sum(amount for _, _, amount in events)  # balance before the oldest known deal
    known_start = start > EPS
    current, base = start, start if known_start else None
    base_time = events[0][0] if events else now
    history, deposits = [], 0.0
    for t, kind, amount in events:
        before = current
        current += amount
        if kind == "deposit":
            deposits += amount
            if base is None or base <= EPS:
                base, base_time = current, t
            else:
                base += amount
        elif kind == "withdrawal":
            taken = -amount
            growth = (before - base) / base if base and base > EPS else 0.0
            on_rule = growth >= target - 1e-9
            history.append({
                "time": t, "amount": round(taken, 2), "balance_before": round(before, 2),
                "base": round(base or 0, 2), "growth_pct": round(growth * 100, 2), "by_rule": on_rule,
                "suggested": round(max(before - (base or 0), 0) * share, 2) if on_rule else 0.0,
            })
            if current > EPS:
                base, base_time = current, t
            else:
                base = None  # account emptied; the next deposit starts it again

    if base is None or base <= EPS:
        return {"ready": False, "reached": False, "balance": round(balance, 2), "history": history[::-1],
                "totals": _totals(history, deposits), "target_pct": settings["target_pct"],
                "withdraw_pct": settings["withdraw_pct"]}

    goal = base * (1 + target)
    profit = balance - base
    growth = profit / base
    reached = balance >= goal - EPS
    suggested = profit * share if reached else 0.0
    monthly, eta = _rates(growth, base_time, now, target, reached)
    return {
        "ready": True, "known_start": known_start,
        "target_pct": settings["target_pct"], "withdraw_pct": settings["withdraw_pct"],
        "share": round(share, 4),
        "base": round(base, 2), "base_time": base_time, "balance": round(balance, 2),
        "goal": round(goal, 2), "profit": round(profit, 2), "growth_pct": round(growth * 100, 2),
        "progress": round(min(max(growth / target, 0), 1), 4), "remaining": round(max(goal - balance, 0), 2),
        "reached": reached, "suggested": round(suggested, 2), "keep": round(profit - suggested, 2),
        "next_base": round(balance - suggested, 2), "monthly_pct": monthly, "eta_days": eta,
        "history": history[::-1], "totals": _totals(history, deposits),
    }


def _totals(history: list, deposits: float) -> dict:
    return {
        "withdrawn": round(sum(h["amount"] for h in history), 2),
        "by_rule": round(sum(h["amount"] for h in history if h["by_rule"]), 2),
        "outside_rule": round(sum(h["amount"] for h in history if not h["by_rule"]), 2),
        "rule_count": sum(h["by_rule"] for h in history),
        "deposits": round(deposits, 2),
    }
